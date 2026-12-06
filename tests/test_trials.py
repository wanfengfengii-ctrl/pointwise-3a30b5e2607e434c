import json
import os
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from release.closeout import running_workshop


class TwoNodeCase(unittest.TestCase):
    """Two in-process workshop nodes whose role/peer env is switched per call."""

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix='workshop-trial-test-'))
        root = Path(directory)
        self.stack = self.enterContext(ExitStack())
        self.desk_base = self.stack.enter_context(running_workshop(root / 'desk.sqlite'))
        self.recorder_base = self.stack.enter_context(running_workshop(root / 'recorder.sqlite'))
        self.env = {
            'WORKSHOP_TRIAL_PEER': self.recorder_base,
            'WORKSHOP_TRIAL_CUTOFF': 'offer',
        }

    def request(self, base, method, endpoint, body=None, *, status=200, role=None,
                peer_override=None, **query):
        if role is None:
            role = 'desk' if base == self.desk_base else 'recorder'
        peer = peer_override or (self.recorder_base if role == 'desk' else self.desk_base)
        url = base + endpoint
        if query:
            url += '?' + urlencode(query)
        data = None if body is None else json.dumps(body).encode('utf-8')
        env = dict(os.environ, WORKSHOP_TRIAL_ROLE=role, WORKSHOP_TRIAL_PEER=peer)
        with patch.dict(os.environ, env):
            try:
                response = urlopen(Request(url, data=data, method=method,
                                           headers={'Content-Type': 'application/json'}), timeout=5)
            except HTTPError as error:
                response = error
            with response:
                result = json.load(response)
        self.assertEqual(response.code, status, result)
        return result

    def post(self, base, endpoint, status=200, *, role=None, peer_override=None, **body):
        return self.request(base, 'POST', endpoint, body, status=status, role=role,
                            peer_override=peer_override)

    def get(self, base, endpoint, status=200, *, role=None, **query):
        return self.request(base, 'GET', endpoint, status=status, role=role, **query)

    def patch(self, base, endpoint, status=200, *, role=None, **body):
        return self.request(base, 'PATCH', endpoint, body, status=status, role=role)

    def publish(self, base, samples, *, start=5, name='底声'):
        draft = self.post(base, '/drafts', name=name, start=start, samples=samples)
        span = {'start': start, 'stop': start + len(samples)}
        preview = self.post(base, '/previews', draft_id=draft['id'], **span)
        return self.post(base, '/programs', draft_id=draft['id'],
                         revision=preview['revision'], **span)

    def desk_audition(self, bed_samples, voice):
        program = self.publish(self.desk_base, bed_samples, name='源底声')
        station = self.post(self.desk_base, '/stations', shift='practice', position='源台')
        run = self.post(self.desk_base, '/runs', program_id=program['id'],
                        station_id=station['id'], start=program['start'],
                        stop=program['stop'], effective_offset=0)['run']
        meter = self.post(self.desk_base, '/meter-simulations', run_id=run['id'],
                          start=program['start'], voice=voice)
        take = self.post(self.desk_base, '/takes', run_id=run['id'], start=run['start'],
                         stop=run['stop'], sample_start=run['start'],
                         samples=meter['samples'])['take']
        seal = self.post(self.desk_base, '/seals', take_id=take['id'])
        replacement = self.publish(self.desk_base, [v + 3 for v in bed_samples], name='换底')
        return self.post(self.desk_base, '/auditions', seal_id=seal['id'],
                         program_id=replacement['id'], start=seal['start'], stop=seal['stop'])

    def recorder_station(self, position='试录台'):
        return self.post(self.recorder_base, '/stations', role='recorder',
                         shift='practice', position=position)['id']

    def seal_named_trial(self, trial, audition, voice):
        playout = self.post(self.recorder_base, '/trial-runs', role='recorder',
                            request_id=f'play-{trial["trial_id"]}', trial_id=trial['trial_id'])
        run = playout['run']
        self.assertEqual(playout['readback']['samples'], audition['samples'])
        meter = self.post(self.recorder_base, '/meter-simulations', role='recorder',
                          run_id=run['id'], start=run['start'], voice=voice)
        take = self.post(self.recorder_base, '/takes', role='recorder', run_id=run['id'],
                         start=run['start'], stop=run['stop'], sample_start=run['start'],
                         samples=meter['samples'])['take']
        seal = self.post(self.recorder_base, '/seals', role='recorder', take_id=take['id'])
        return playout, meter, seal


class FilmTrialTests(TwoNodeCase):
    def test_named_trial_evidence_governs_issuance(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station()
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-1',
                          audition_id=audition['id'], station_id=station_id)
        self.assertEqual('registered', trial['phase'])
        self.assertIsNone(trial['evidence'])
        # No evidence yet: issuance stays pending and creates nothing.
        pending = self.post(self.desk_base, '/films', status=202, request_id='film-1',
                            audition_id=audition['id'])
        self.assertEqual('registered', pending['phase'])

        # An ordinary seal with identical readings cannot authorize the film.
        ordinary_program = self.publish(self.recorder_base, [4], name='普通底声')
        ordinary_station = self.post(self.recorder_base, '/stations', role='recorder',
                                     shift='practice', position='普通台')
        ordinary_run = self.post(self.recorder_base, '/runs', role='recorder',
                                 program_id=ordinary_program['id'],
                                 station_id=ordinary_station['id'], start=5, stop=6,
                                 effective_offset=0)['run']
        ordinary_meter = self.post(self.recorder_base, '/meter-simulations', role='recorder',
                                   run_id=ordinary_run['id'], start=5, voice=[3])
        ordinary_take = self.post(self.recorder_base, '/takes', role='recorder',
                                  run_id=ordinary_run['id'], start=5, stop=6, sample_start=5,
                                  samples=ordinary_meter['samples'])['take']
        ordinary_seal = self.post(self.recorder_base, '/seals', role='recorder',
                                  take_id=ordinary_take['id'])
        self.assertIsNone(ordinary_seal['provenance']['trial_id'])
        still_pending = self.post(self.desk_base, '/films', status=202, request_id='film-1',
                                  audition_id=audition['id'])
        self.assertEqual('registered', still_pending['phase'])

        offered = self.post(self.desk_base, '/film-trials/offer', request_id='offer-1',
                            trial_id=trial['trial_id'])
        self.assertEqual('ready', offered['phase'])
        playout, meter, seal = self.seal_named_trial(trial, audition, [3])
        self.assertEqual([7], meter['samples'])
        self.assertEqual(trial['trial_id'], seal['provenance']['trial_id'])
        self.assertEqual(audition['id'], seal['provenance']['audition_id'])

        issued = self.post(self.desk_base, '/films', request_id='film-1',
                           audition_id=audition['id'])
        self.assertEqual([4], issued['film']['samples'])
        evidence = issued['evidence']
        self.assertEqual((trial['trial_id'], audition['id'], station_id),
                         (evidence['trial_id'], evidence['audition_id'], evidence['station_id']))
        self.assertEqual((playout['run']['id'], seal['id']),
                         (evidence['run_id'], evidence['seal_id']))
        self.assertEqual(([4], [7]), (evidence['actual'], evidence['meter']))
        # GET /films keeps the film, evidence and original first receipt.
        collected = self.get(self.desk_base, '/films', film_id=issued['film']['id'])
        self.assertEqual(issued, collected)
        self.assertEqual('issued', self.get(self.desk_base, '/film-trials',
                                             trial_id=trial['trial_id'])['phase'])
        # A different request id on the same registered audition is refused.
        conflict = self.post(self.desk_base, '/films', status=409, request_id='film-1b',
                             audition_id=audition['id'])
        self.assertEqual('trial_already_issued', conflict['error']['code'])

    def test_saturated_named_seal_fails_the_trial(self):
        audition = self.desk_audition([4], [1])
        station_id = self.recorder_station('顶格台')
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-sat',
                          audition_id=audition['id'], station_id=station_id)
        self.post(self.desk_base, '/film-trials/offer', request_id='offer-sat',
                  trial_id=trial['trial_id'])
        _, meter, seal = self.seal_named_trial(trial, audition, [6])
        self.assertEqual(([10], [10]), (meter['samples'], seal['meter']))
        refusal = self.post(self.desk_base, '/films', status=409, request_id='film-sat',
                            audition_id=audition['id'])
        self.assertEqual('trial_saturated', refusal['error']['code'])
        view = self.get(self.desk_base, '/film-trials', trial_id=trial['trial_id'])
        self.assertEqual('failed', view['phase'])
        self.assertIn(10, view['evidence']['meter'])
        # The failure conclusion is stable and blocks later retries.
        self.assertEqual('trial_saturated', self.post(
            self.desk_base, '/films', status=409, request_id='film-sat',
            audition_id=audition['id'])['error']['code'])
        self.assertEqual([], self.get(self.desk_base, '/closeout', shift='practice')['entries'])

    def test_one_trial_per_audition_and_request_semantics(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station()
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-once',
                          audition_id=audition['id'], station_id=station_id)
        duplicate = self.post(self.desk_base, '/film-trials', status=409,
                              request_id='reg-other', audition_id=audition['id'],
                              station_id=station_id)
        self.assertEqual('trial_already_registered', duplicate['error']['code'])
        # Same id, same params replays; changed params conflict.
        self.assertEqual(trial['trial_id'], self.post(
            self.desk_base, '/film-trials', request_id='reg-once',
            audition_id=audition['id'], station_id=station_id)['trial_id'])
        changed = self.post(self.desk_base, '/film-trials', status=409,
                            request_id='reg-once', audition_id=audition['id'],
                            station_id=station_id + 1)
        self.assertEqual('request_conflict', changed['error']['code'])
        # Structural and unknown reference errors.
        self.assertEqual('invalid_request', self.post(
            self.desk_base, '/film-trials', status=400, request_id='bad',
            audition_id='x', station_id=station_id)['error']['code'])
        self.assertEqual('trial_not_found', self.get(
            self.desk_base, '/film-trials', status=404, trial_id=9999)['error']['code'])
        self.assertEqual('trial_not_found', self.post(
            self.recorder_base, '/trial-runs', status=404, role='recorder',
            request_id='ghost', trial_id=9999)['error']['code'])

    def test_named_take_must_cover_whole_interval_but_chunks_are_allowed(self):
        audition = self.desk_audition([0, 0], [1, 1])
        station_id = self.recorder_station('分段台')
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-span',
                          audition_id=audition['id'], station_id=station_id)
        self.post(self.desk_base, '/film-trials/offer', request_id='offer-span',
                  trial_id=trial['trial_id'])
        playout = self.post(self.recorder_base, '/trial-runs', role='recorder',
                            request_id='play-span', trial_id=trial['trial_id'])
        run = playout['run']
        bad_span = self.post(self.recorder_base, '/takes', status=409, role='recorder',
                             run_id=run['id'], start=run['start'], stop=run['start'] + 1,
                             sample_start=run['start'], samples=[4])
        self.assertEqual('trial_span_required', bad_span['error']['code'])
        first = self.post(self.recorder_base, '/takes', role='recorder', run_id=run['id'],
                          start=run['start'], stop=run['stop'], sample_start=run['start'],
                          samples=[4])
        self.assertEqual([6], first['coverage']['missing'])
        patched = self.patch(self.recorder_base, '/takes', take_id=first['take']['id'],
                             run_id=run['id'], start=6, samples=[4])
        self.assertEqual([], patched['missing'])
        seal = self.post(self.recorder_base, '/seals', role='recorder',
                         take_id=first['take']['id'])
        self.assertEqual((5, 7), (seal['start'], seal['stop']))
        issued = self.post(self.desk_base, '/films', request_id='film-span',
                           audition_id=audition['id'])
        self.assertEqual([4, 4], issued['evidence']['meter'])

    def test_recorder_rejects_second_playout_and_cancelled_orders(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station()
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-play',
                          audition_id=audition['id'], station_id=station_id)
        # Before the claim reaches the recorder, the node has never seen the order.
        self.assertEqual('trial_not_found', self.post(
            self.recorder_base, '/trial-runs', status=404, role='recorder',
            request_id='early', trial_id=trial['trial_id'])['error']['code'])
        self.post(self.desk_base, '/film-trials/offer', request_id='offer-play',
                  trial_id=trial['trial_id'])
        playout = self.post(self.recorder_base, '/trial-runs', role='recorder',
                            request_id='play-1', trial_id=trial['trial_id'])
        # Same id and params replay the single attempt; a new id conflicts.
        self.assertEqual(playout, self.post(self.recorder_base, '/trial-runs', role='recorder',
                                            request_id='play-1', trial_id=trial['trial_id']))
        second = self.post(self.recorder_base, '/trial-runs', status=409, role='recorder',
                           request_id='play-2', trial_id=trial['trial_id'])
        self.assertEqual('trial_run_exists', second['error']['code'])

    def test_offer_cutoff_blocks_cancellation_after_claim(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station('截止台')
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-cut',
                          audition_id=audition['id'], station_id=station_id)
        # Cancellation while still registered is allowed and blocks a later offer.
        cancelled = self.post(self.desk_base, '/film-trials/cancel', request_id='cancel-cut',
                              trial_id=trial['trial_id'])
        self.assertEqual('cancelled', cancelled['phase'])
        self.assertEqual('trial_cancelled', self.post(
            self.desk_base, '/film-trials/offer', status=409, request_id='offer-cut',
            trial_id=trial['trial_id'])['error']['code'])

        other = self.post(self.desk_base, '/film-trials', request_id='reg-cut-2',
                          audition_id=self.desk_audition([0], [1])['id'],
                          station_id=station_id)
        self.post(self.desk_base, '/film-trials/offer', request_id='offer-cut-2',
                  trial_id=other['trial_id'])
        # Under the offer cutoff, a signed-out claim can no longer be withdrawn.
        refusal = self.post(self.desk_base, '/film-trials/cancel', status=409,
                            request_id='cancel-cut-2', trial_id=other['trial_id'])
        self.assertEqual('cancel_cutoff_passed', refusal['error']['code'])


    def test_playout_cutoff_allows_cancellation_while_unconfirmed(self):
        with patch.dict(os.environ, {'WORKSHOP_TRIAL_CUTOFF': 'playout'}):
            audition = self.desk_audition([0], [1])
            station_id = self.recorder_station('播放截止台')
            trial = self.post(self.desk_base, '/film-trials', request_id='reg-pl',
                              audition_id=audition['id'], station_id=station_id)
            offered = self.post(self.desk_base, '/film-trials/offer', request_id='offer-pl',
                                trial_id=trial['trial_id'])
            self.assertEqual('ready', offered['phase'])
            # Point the desk at an unreachable peer: cancellation stays pending (202).
            pending = self.post(self.desk_base, '/film-trials/cancel', status=202,
                                request_id='cancel-pl', trial_id=trial['trial_id'],
                                peer_override='http://127.0.0.1:9')
            self.assertEqual('pending', pending['phase'])
            self.assertEqual('pending', self.get(
                self.desk_base, '/film-trials', trial_id=trial['trial_id'])['phase'])
            # Queries never advance the flow.
            self.assertEqual('pending', self.get(
                self.desk_base, '/film-trials', trial_id=trial['trial_id'])['phase'])
            # Once the peer is reachable again, the same id confirms the cancellation.
            confirmed = self.post(self.desk_base, '/film-trials/cancel',
                                  request_id='cancel-pl', trial_id=trial['trial_id'])
            self.assertEqual('cancelled', confirmed['phase'])
            blocked = self.post(self.recorder_base, '/trial-runs', status=409,
                                request_id='play-blocked', trial_id=trial['trial_id'])
            self.assertEqual('trial_cancelled', blocked['error']['code'])


    def test_evidence_survives_normal_readback_retirement(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station('清退台')
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-retire',
                          audition_id=audition['id'], station_id=station_id)
        self.post(self.desk_base, '/film-trials/offer', request_id='offer-retire',
                  trial_id=trial['trial_id'])
        playout, meter, seal = self.seal_named_trial(trial, audition, [3])
        # Retire the temporary readback the way an ordinary shift closeout would.
        take_id = self.get(self.recorder_base, '/takes', role='recorder',
                           take_id=seal['provenance']['take_id'])['take']['id']
        retired = self.post(self.recorder_base, '/retirements', role='recorder', take_id=take_id)
        self.assertTrue(retired['retired'])
        # The desk still verifies the named seal from its sealed actual samples.
        issued = self.post(self.desk_base, '/films', request_id='film-retire',
                           audition_id=audition['id'])
        self.assertEqual(seal['id'], issued['evidence']['seal_id'])
        self.assertEqual([4], issued['evidence']['actual'])

    def test_cancelled_claim_cannot_be_revived_by_late_offer(self):
        audition = self.desk_audition([0], [1])
        station_id = self.recorder_station('撤办台')
        trial = self.post(self.desk_base, '/film-trials', request_id='reg-revive',
                          audition_id=audition['id'], station_id=station_id)
        cancelled = self.post(self.desk_base, '/film-trials/cancel',
                              request_id='cancel-revive', trial_id=trial['trial_id'])
        self.assertEqual('cancelled', cancelled['phase'])
        # The recorder has never seen the order, so a playout stays unknown.
        self.assertEqual('trial_not_found', self.post(
            self.recorder_base, '/trial-runs', status=404, request_id='play-revive',
            trial_id=trial['trial_id'])['error']['code'])
        # A late offer must not create a usable claim at the recording station.
        self.assertEqual('trial_cancelled', self.post(
            self.desk_base, '/film-trials/offer', status=409, request_id='offer-revive',
            trial_id=trial['trial_id'])['error']['code'])


    def test_structure_errors_are_400_and_unknown_references_404(self):
        for bad in (
            {'request_id': '', 'audition_id': 1, 'station_id': 1},
            {'request_id': 'r', 'audition_id': -1, 'station_id': 1},
            {'request_id': 'r', 'audition_id': 1, 'station_id': True},
            {'request_id': 'r', 'audition_id': 1},
        ):
            self.assertEqual('invalid_request', self.post(
                self.desk_base, '/film-trials', status=400, **bad)['error']['code'])
        self.assertEqual('invalid_request', self.post(
            self.desk_base, '/film-trials/offer', status=400,
            request_id='r', trial_id='nope')['error']['code'])
        self.assertEqual('invalid_request', self.post(
            self.recorder_base, '/trial-runs', status=400,
            request_id='r', trial_id=None)['error']['code'])
        # GET query validation uses the same structural status.
        self.assertEqual('invalid_request', self.request(
            self.desk_base, 'GET', '/film-trials', status=400, trial_id='x')['error']['code'])
        # Unknown positive references stay 404.
        self.assertEqual('trial_not_found', self.get(
            self.desk_base, '/film-trials', status=404, trial_id=4242)['error']['code'])
        self.assertEqual('trial_not_found', self.post(
            self.recorder_base, '/trial-runs', status=404,
            request_id='r', trial_id=4242)['error']['code'])

    def test_playout_cutoff_refuses_cancel_after_first_playout(self):
        with patch.dict(os.environ, {'WORKSHOP_TRIAL_CUTOFF': 'playout'}):
            audition = self.desk_audition([0], [1])
            station_id = self.recorder_station('实送截止台')
            trial = self.post(self.desk_base, '/film-trials', request_id='reg-pc',
                              audition_id=audition['id'], station_id=station_id)
            self.post(self.desk_base, '/film-trials/offer', request_id='offer-pc',
                      trial_id=trial['trial_id'])
            self.post(self.recorder_base, '/trial-runs', request_id='play-pc',
                      trial_id=trial['trial_id'])
            refusal = self.post(self.desk_base, '/film-trials/cancel', status=409,
                                request_id='cancel-pc', trial_id=trial['trial_id'])
            self.assertEqual('cancel_cutoff_passed', refusal['error']['code'])
            # The order and its single attempt remain usable afterwards.
            self.assertEqual('ready', self.get(
                self.desk_base, '/film-trials', trial_id=trial['trial_id'])['phase'])


if __name__ == '__main__':
    unittest.main()
