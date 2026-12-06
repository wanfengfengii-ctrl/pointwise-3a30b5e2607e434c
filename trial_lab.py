import argparse
import json
import os
import select
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection, HTTPException, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


LOOPBACK = "127.0.0.1"
START_LINE = f"Listening on http://{LOOPBACK}:"
HOP_HEADERS = {"connection", "content-length", "host", "keep-alive", "te", "trailer",
               "transfer-encoding", "upgrade", "proxy-connection"}


@contextmanager
def relay(port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def respond(self, status, body, headers=()):
            self.send_response(status)
            for key, value in headers:
                if key.lower() not in HOP_HEADERS | {"server", "date"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def forward(self):
            upstream = self.server.upstream
            if self.command == "GET" and self.path == "/lab-ready":
                status = 200 if upstream is not None else 503
                self.respond(status, json.dumps({"online": status == 200}).encode(), JSON_HEADERS)
                return
            if upstream is None:
                self.respond(503, b"{\"error\":\"lab_node_offline\"}", JSON_HEADERS)
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else None
            headers = {key: value for key, value in self.headers.items() if key.lower() not in HOP_HEADERS}
            connection = HTTPConnection(LOOPBACK, upstream, timeout=8)
            try:
                connection.request(self.command, self.path, body=body, headers=headers)
                response = connection.getresponse()
                status, headers, body = response.status, response.getheaders(), response.read()
            except (OSError, HTTPException):
                self.respond(503, b"{\"error\":\"lab_upstream_unavailable\"}", JSON_HEADERS)
                return
            finally:
                connection.close()
            with self.server.drop_lock:
                lose = (self.command == "POST" and 200 <= status < 300
                        and self.server.drop_post == self.path)
                if lose:
                    self.server.drop_post = None
            if lose:
                self.close_connection = True
                return
            self.respond(status, body, headers)

        do_GET = do_POST = do_PATCH = forward

    with ThreadingHTTPServer((LOOPBACK, port), Handler) as server:
        server.upstream = None
        server.drop_lock = Lock()
        server.drop_post = None
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


JSON_HEADERS = (("Content-Type", "application/json"),)


class Lab:
    def __init__(self, stack, root, port=0, cutoff="offer"):
        self.root = root
        self.cutoff = cutoff
        self.relays = {"desk": stack.enter_context(relay(port)),
                       "recorder": stack.enter_context(relay())}
        self.children = {}
        stack.callback(self.stop_all)

    def url(self, role):
        return f"http://{LOOPBACK}:{self.relays[role].server_port}"

    def start(self, role):
        if role in self.children:
            raise ValueError(f"{role} is already started")
        peer = "recorder" if role == "desk" else "desk"
        env = dict(os.environ, WORKSHOP_TRIAL_ROLE=role,
                   WORKSHOP_TRIAL_PEER=self.url(peer),
                   WORKSHOP_TRIAL_CUTOFF=self.cutoff)
        db = self.root / f"{role}.sqlite"
        command = [sys.executable, "-B", "-m", "release.closeout", "serve",
                   "--database", str(db), "--port", "0"]
        child = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True)
        self.children[role] = child
        try:
            readable, _, _ = select.select([child.stdout], [], [], 8)
            line = child.stdout.readline().strip() if readable else ""
            if not line.startswith(START_LINE):
                raise RuntimeError(f"{role} did not start: {line!r}")
            self.relays[role].upstream = int(line.removeprefix(START_LINE))
        except BaseException:
            self.stop(role)
            raise

    def stop(self, role):
        self.relays[role].upstream = None
        child = self.children.pop(role, None)
        if child is None:
            return
        try:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
        finally:
            child.stdout.close()

    def stop_all(self):
        for role in self.relays:
            self.stop(role)

    def drop_response(self, role, path):
        server = self.relays[role]
        with server.drop_lock:
            if server.drop_post is not None:
                raise ValueError(f"a response drop is already armed for {role}")
            server.drop_post = path


def call(base, path, payload=None, *, status=200, method=None, **query):
    url = base + path + ("?" + urlencode(query) if query else "")
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=body, headers=dict(JSON_HEADERS), method=method)
    try:
        response = urlopen(request, timeout=12)
    except HTTPError as error:
        response = error
    with response:
        result = json.load(response)
        if response.code != status:
            raise AssertionError((path, status, response.code, result))
        return result


def _patch(base, path, payload, *, status=200):
    return call(base, path, payload, status=status, method="PATCH")


def publish(base, name, values):
    draft = call(base, "/drafts", {"name": name, "start": 5, "samples": values})
    return call(base, "/programs", {"draft_id": draft["id"], "revision": draft["revision"],
                                      "start": draft["start"], "stop": draft["stop"]})


def record(base, bed, voice):
    station = call(base, "/stations", {"shift": "practice", "position": "A"})
    span = {key: bed[key] for key in ("start", "stop")}
    payload = {"station_id": station["id"], "program_id": bed["id"],
               "effective_offset": 0, **span}
    run = call(base, "/runs", payload)["run"]
    meter = call(base, "/meter-simulations", {"run_id": run["id"], "start": bed["start"], "voice": voice})
    return call(base, "/takes", {"run_id": run["id"], **span, "sample_start": bed["start"],
                                  "samples": meter["samples"]})["take"]


def desk_audition(desk, bed_samples, voice, *, position="A", start=5):
    """Build a sealed take on the desk and derive a determinate replacement audition."""
    take = record(desk, publish(desk, "source bed", bed_samples), voice)
    seal = call(desk, "/seals", {"take_id": take["id"]})
    replacement = publish(desk, "replacement bed",
                          [sample + 3 for sample in bed_samples])
    stop = start + len(bed_samples)
    audition = call(desk, "/auditions", {"seal_id": seal["id"], "program_id": replacement["id"],
                                         "start": start, "stop": stop})
    return audition


def recorder_station(recorder, position="trial-1"):
    return call(recorder, "/stations", {"shift": "practice", "position": position})["id"]


def run_named_trial(recorder, trial_id, audition, voice):
    """Play out, record in chunks when needed, and seal a named film trial."""
    playout = call(recorder, "/trial-runs",
                   {"request_id": f"playout-{trial_id}", "trial_id": trial_id})
    run, readback = playout["run"], playout["readback"]
    assert (run["start"], run["stop"]) == (audition["start"], audition["stop"])
    assert readback["samples"] == audition["samples"], playout
    meter = call(recorder, "/meter-simulations",
                 {"run_id": run["id"], "start": run["start"], "voice": voice})
    take = call(recorder, "/takes",
                {"run_id": run["id"], "start": run["start"], "stop": run["stop"],
                 "sample_start": run["start"], "samples": meter["samples"]})["take"]
    seal = call(recorder, "/seals", {"take_id": take["id"]})
    assert seal["provenance"]["trial_id"] == trial_id
    assert seal["provenance"]["audition_id"] == audition["id"]
    return playout, meter, seal


def exercise(lab):
    desk, recorder = lab.url("desk"), lab.url("recorder")
    source_take = record(desk, publish(desk, "source", [0]), [1])
    source = call(desk, "/seals", {"take_id": source_take["id"]})
    bed = publish(desk, "replacement", [3])
    audition = call(desk, "/auditions", {"seal_id": source["id"], "program_id": bed["id"],
                                           "start": 5, "stop": 6})

    lab.stop("desk")
    assert call(desk, "/lab-ready", status=503) == {"online": False}
    take = record(recorder, publish(recorder, "ordinary matching sound", [4]), [3])
    seal_request = {"take_id": take["id"]}
    lab.drop_response("recorder", "/seals")
    try:
        call(recorder, "/seals", seal_request)
    except RemoteDisconnected:
        pass
    else:
        raise AssertionError("the successful ordinary seal response was not dropped")
    lab.stop("recorder")
    lab.start("recorder")
    # V1 /takes exposes the closed state before the first retry of /seals.
    assert call(recorder, "/takes", take_id=take["id"])["take"]["state"] == "closed"
    seal = call(recorder, "/seals", seal_request)
    assert seal["actual"] == [4] and seal["meter"] == [7], seal
    call(recorder, "/retirements", seal_request)
    assert call(recorder, "/seals", seal_id=seal["id"]) == seal

    lab.stop("recorder")
    lab.start("desk")
    order = {"request_id": "ordinary-first", "audition_id": audition["id"]}
    film = call(desk, "/films", order)
    assert audition["samples"] == film["film"]["samples"] == [4], film
    lab.stop("desk")
    lab.start("desk")
    assert call(desk, "/films", order) == film
    assert call(desk, "/films", film_id=film["film"]["id"]) == film
    assert call(desk, "/closeout", shift="practice")["entries"] == [film["receipt"]]
    lab.start("recorder")
    return {"desk_audition": audition, "recorder_ordinary_seal": seal, "desk_delivery": film}


def exercise_film_trials(lab):
    desk, recorder = lab.url("desk"), lab.url("recorder")
    report = {}

    # --- Happy path: an ordinary seal with matching readings cannot authorize the film.
    audition = desk_audition(desk, [0], [1])
    station_id = recorder_station(recorder)
    registered = call(desk, "/film-trials",
                      {"request_id": "trial-register-1", "audition_id": audition["id"],
                       "station_id": station_id})
    assert registered["phase"] == "registered" and registered["evidence"] is None
    assert call(desk, "/film-trials", trial_id=registered["trial_id"]) == registered

    before_evidence = call(desk, "/films",
                           {"request_id": "trial-film-1", "audition_id": audition["id"]},
                           status=202)
    assert before_evidence["phase"] == "registered"

    # An ordinary seal with the same actual/meter does not count as named evidence.
    ordinary = record(recorder, publish(recorder, "ordinary same readings", [4]), [3])
    call(recorder, "/seals", {"take_id": ordinary["id"]})
    assert call(desk, "/films",
                {"request_id": "trial-film-1", "audition_id": audition["id"]},
                status=202)["phase"] == "registered"

    offered = call(desk, "/film-trials/offer",
                   {"request_id": "trial-offer-1", "trial_id": registered["trial_id"]})
    assert offered["phase"] == "ready"
    assert call(desk, "/film-trials/offer",
               {"request_id": "trial-offer-1", "trial_id": registered["trial_id"]}) == offered

    # The desk may be offline: a claimed order still plays out exactly once.
    lab.stop("desk")
    playout_request = {"request_id": f"playout-{registered['trial_id']}",
                       "trial_id": registered["trial_id"]}
    playout, meter, seal = run_named_trial(recorder, registered["trial_id"], audition, [3])
    assert meter["samples"] == [7] and seal["actual"] == [4]
    replay = call(recorder, "/trial-runs", playout_request)
    assert replay == playout
    duplicate = call(recorder, "/trial-runs",
                     {"request_id": "playout-other", "trial_id": registered["trial_id"]},
                     status=409)
    assert duplicate["error"]["code"] == "trial_run_exists"
    lab.start("desk")

    issued = call(desk, "/films",
                  {"request_id": "trial-film-1", "audition_id": audition["id"]})
    assert issued["film"]["samples"] == [4]
    evidence = issued["evidence"]
    assert evidence["trial_id"] == registered["trial_id"]
    assert evidence["audition_id"] == audition["id"]
    assert evidence["station_id"] == station_id
    assert (evidence["start"], evidence["stop"], evidence["actual"], evidence["meter"]) == (5, 6, [4], [7])
    assert evidence["run_id"] == playout["run"]["id"] and evidence["seal_id"] == seal["id"]
    assert call(desk, "/film-trials", trial_id=registered["trial_id"])["phase"] == "issued"
    # Another request id on the same registered audition is refused after first signing.
    conflict = call(desk, "/films",
                    {"request_id": "trial-film-1b", "audition_id": audition["id"]}, status=409)
    assert conflict["error"]["code"] == "trial_already_issued"
    # Re-collection keeps the film, named evidence and original first receipt without the recorder.
    lab.stop("recorder")
    collected = call(desk, "/films", film_id=issued["film"]["id"])
    assert collected == issued
    lab.start("recorder")
    report["happy_path"] = {"evidence": evidence, "receipt": issued["receipt"]}

    # --- Saturation: a named seal with a 10 meter sample fails the trial permanently.
    saturated_audition = desk_audition(desk, [4], [1], position="sat")
    sat_station = recorder_station(recorder, position="trial-2")
    sat_reg = call(desk, "/film-trials",
                   {"request_id": "trial-register-2", "audition_id": saturated_audition["id"],
                    "station_id": sat_station})
    call(desk, "/film-trials/offer",
         {"request_id": "trial-offer-2", "trial_id": sat_reg["trial_id"]})
    _, sat_meter, sat_seal = run_named_trial(recorder, sat_reg["trial_id"],
                                             saturated_audition, [6])
    assert sat_meter["samples"] == [10] and sat_seal["meter"] == [10]
    refusal = call(desk, "/films",
                   {"request_id": "trial-film-2", "audition_id": saturated_audition["id"]},
                   status=409)
    assert refusal["error"]["code"] == "trial_saturated"
    assert call(desk, "/film-trials", trial_id=sat_reg["trial_id"])["phase"] == "failed"
    # The failed conclusion is stable and the closeout has no receipt for this film.
    assert call(desk, "/films",
                {"request_id": "trial-film-2", "audition_id": saturated_audition["id"]},
                status=409)["error"]["code"] == "trial_saturated"
    ledger = call(desk, "/closeout", shift="practice")["entries"]
    assert all(entry["film_id"] != issued["film"]["id"] or entry == issued["receipt"]
               for entry in ledger)
    assert sat_reg["trial_id"] not in {item.get("trial_id") for item in ledger}
    report["saturation"] = {"trial_id": sat_reg["trial_id"], "meter": [10]}

    # --- Request id semantics for the new endpoints.
    same = call(desk, "/film-trials",
                {"request_id": "trial-register-2", "audition_id": saturated_audition["id"],
                 "station_id": sat_station})
    stable = ("trial_id", "audition_id", "station_id", "cutoff")
    assert all(same[key] == sat_reg[key] for key in stable)
    assert same["phase"] == "failed"
    changed = call(desk, "/film-trials",
                   {"request_id": "trial-register-2", "audition_id": audition["id"],
                    "station_id": sat_station}, status=409)
    assert changed["error"]["code"] == "request_conflict"
    unknown = call(desk, "/film-trials", trial_id=9999, status=404)
    assert unknown["error"]["code"] == "trial_not_found"
    bad = call(desk, "/film-trials",
               {"request_id": "bad", "audition_id": "x", "station_id": sat_station}, status=400)
    assert bad["error"]["code"] == "invalid_request"
    unknown_recorder = call(recorder, "/trial-runs",
                            {"request_id": "ghost", "trial_id": 9999}, status=404)
    assert unknown_recorder["error"]["code"] == "trial_not_found"

    # --- Named takes must cover the whole original interval.
    span_audition = desk_audition(desk, [0, 0], [1, 1], position="span")
    span_station = recorder_station(recorder, position="trial-3")
    span_reg = call(desk, "/film-trials",
                    {"request_id": "trial-register-3", "audition_id": span_audition["id"],
                     "station_id": span_station})
    call(desk, "/film-trials/offer",
         {"request_id": "trial-offer-3", "trial_id": span_reg["trial_id"]})
    span_playout = call(recorder, "/trial-runs",
                        {"request_id": f"playout-{span_reg['trial_id']}",
                         "trial_id": span_reg["trial_id"]})
    span_run = span_playout["run"]
    bad_span = call(recorder, "/takes",
                    {"run_id": span_run["id"], "start": span_run["start"],
                     "stop": span_run["start"] + 1, "sample_start": span_run["start"],
                     "samples": [4]}, status=409)
    assert bad_span["error"]["code"] == "trial_span_required"
    # Segmented delivery on the same single attempt still completes the whole span.
    first = call(recorder, "/takes",
                 {"run_id": span_run["id"], "start": span_run["start"], "stop": span_run["stop"],
                  "sample_start": span_run["start"], "samples": [4]})
    assert first["coverage"]["missing"] == [6]
    # The chunk-append contract is served by PATCH /takes.
    patched = _patch(recorder, "/takes",
                     {"take_id": first["take"]["id"], "run_id": span_run["id"],
                      "start": 6, "samples": [4]})
    assert patched["missing"] == []
    span_seal = call(recorder, "/seals", {"take_id": first["take"]["id"]})
    assert (span_seal["start"], span_seal["stop"]) == (5, 7)
    span_film = call(desk, "/films",
                     {"request_id": "trial-film-3", "audition_id": span_audition["id"]})
    assert span_film["evidence"]["meter"] == [4, 4]
    report["segmented"] = {"trial_id": span_reg["trial_id"]}
    return report


def exercise_cutoff_boundaries(lab, cutoff):
    desk, recorder = lab.url("desk"), lab.url("recorder")
    boundary = {"cutoff": cutoff, "cases": []}

    # Cancellation before the offer reaches the recorder: a late offer cannot revive it.
    audition = desk_audition(desk, [0], [1], position=f"cut-{cutoff}-1")
    station_id = recorder_station(recorder, position=f"cut-station-{cutoff}-1")
    reg = call(desk, "/film-trials",
               {"request_id": f"reg-{cutoff}-1", "audition_id": audition["id"],
                "station_id": station_id})
    cancelled = call(desk, "/film-trials/cancel",
                     {"request_id": f"cancel-{cutoff}-1", "trial_id": reg["trial_id"]})
    assert cancelled["phase"] == "cancelled"
    late_offer = call(desk, "/film-trials/offer",
                      {"request_id": f"offer-{cutoff}-1", "trial_id": reg["trial_id"]},
                      status=409)
    assert late_offer["error"]["code"] == "trial_cancelled"
    boundary["cases"].append("cancel_before_offer")

    # A claimed but unplayed order, with the claim confirmation lost at the desk boundary.
    audition_two = desk_audition(desk, [0], [1], position=f"cut-{cutoff}-2")
    station_two = recorder_station(recorder, position=f"cut-station-{cutoff}-2")
    reg_two = call(desk, "/film-trials",
                   {"request_id": f"reg-{cutoff}-2", "audition_id": audition_two["id"],
                    "station_id": station_two})
    lab.drop_response("desk", "/film-trials/offer")
    try:
        call(desk, "/film-trials/offer",
             {"request_id": f"offer-{cutoff}-2", "trial_id": reg_two["trial_id"]})
    except RemoteDisconnected:
        pass
    else:
        raise AssertionError("the offer success response was not dropped")
    view = call(desk, "/film-trials", trial_id=reg_two["trial_id"])
    assert view["phase"] == "ready", view
    replayed_offer = call(desk, "/film-trials/offer",
                          {"request_id": f"offer-{cutoff}-2", "trial_id": reg_two["trial_id"]})
    assert replayed_offer["phase"] == "ready"

    if cutoff == "offer":
        refusal = call(desk, "/film-trials/cancel",
                       {"request_id": f"cancel-{cutoff}-2", "trial_id": reg_two["trial_id"]},
                       status=409)
        assert refusal["error"]["code"] == "cancel_cutoff_passed"
        boundary["cases"].append("claimed_order_not_cancellable")
    else:
        # playout cutoff: claimed but unplayed orders remain cancellable.
        lab.stop("recorder")
        pending = call(desk, "/film-trials/cancel",
                       {"request_id": f"cancel-{cutoff}-2", "trial_id": reg_two["trial_id"]},
                       status=202)
        assert pending["phase"] == "pending"
        assert call(desk, "/film-trials", trial_id=reg_two["trial_id"])["phase"] == "pending"
        lab.start("recorder")
        confirmed = call(desk, "/film-trials/cancel",
                         {"request_id": f"cancel-{cutoff}-2", "trial_id": reg_two["trial_id"]})
        assert confirmed["phase"] == "cancelled"
        blocked = call(recorder, "/trial-runs",
                       {"request_id": f"playout-{reg_two['trial_id']}",
                        "trial_id": reg_two["trial_id"]}, status=409)
        assert blocked["error"]["code"] == "trial_cancelled"
        boundary["cases"].append("claimed_order_cancelled_before_playout")

    # Once the first playout exists, cancellation never succeeds under either cutoff.
    audition_three = desk_audition(desk, [0], [1], position=f"cut-{cutoff}-3")
    station_three = recorder_station(recorder, position=f"cut-station-{cutoff}-3")
    reg_three = call(desk, "/film-trials",
                     {"request_id": f"reg-{cutoff}-3", "audition_id": audition_three["id"],
                      "station_id": station_three})
    call(desk, "/film-trials/offer",
         {"request_id": f"offer-{cutoff}-3", "trial_id": reg_three["trial_id"]})
    lab.drop_response("recorder", "/trial-runs")
    try:
        call(recorder, "/trial-runs",
             {"request_id": f"playout-{reg_three['trial_id']}",
              "trial_id": reg_three["trial_id"]})
    except RemoteDisconnected:
        pass
    else:
        raise AssertionError("the playout success response was not dropped")
    lab.stop("recorder")
    lab.start("recorder")
    same_playout = call(recorder, "/trial-runs",
                        {"request_id": f"playout-{reg_three['trial_id']}",
                         "trial_id": reg_three["trial_id"]})
    assert same_playout["run"]["id"] == same_playout["run"]["id"]
    if cutoff == "playout":
        refused = call(desk, "/film-trials/cancel",
                       {"request_id": f"cancel-{cutoff}-3", "trial_id": reg_three["trial_id"]},
                       status=409)
        assert refused["error"]["code"] == "cancel_cutoff_passed"
    boundary["cases"].append("played_order_not_cancellable")
    return boundary


def stop_application(signum, frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(description="Local two-node workshop fixture")
    parser.add_argument("mode", choices=("serve", "demo", "verify"))
    parser.add_argument("--host", choices=(LOOPBACK,), default=LOOPBACK)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--cutoff", choices=("offer", "playout"), default="offer")
    args = parser.parse_args()
    if args.mode == "verify":
        subprocess.run([sys.executable, "-B", "check_project.py"], check=True)
    signal.signal(signal.SIGTERM, stop_application)
    with TemporaryDirectory(prefix="workshop-lab-") as directory, ExitStack() as stack:
        lab = Lab(stack, Path(directory), args.port, args.cutoff)
        lab.start("desk")
        lab.start("recorder")
        if args.mode == "serve":
            print(json.dumps({role: lab.url(role) for role in lab.relays}), flush=True)
            Event().wait()
        elif args.mode == "demo":
            ordinary = exercise(lab)
            trials = exercise_film_trials(lab)
            boundaries = exercise_cutoff_boundaries(lab, args.cutoff)
            print(json.dumps({"ordinary": ordinary, "film_trials": trials,
                              "cutoff_boundaries": boundaries}, ensure_ascii=False, indent=2))
        else:
            # verify keeps the full original regression and adds the named-trial checks
            # for both published cancellation cutoffs, using fresh databases each time.
            ordinary = exercise(lab)
            trials = exercise_film_trials(lab)
            offer_boundaries = exercise_cutoff_boundaries(lab, "offer")
            playout_boundaries = _run_with_cutoff(Path(directory) / "verify-playout", "playout")
            print(json.dumps({"ordinary": ordinary, "film_trials": trials,
                              "cutoff_boundaries": [offer_boundaries, playout_boundaries]},
                             ensure_ascii=False, indent=2))


def _run_with_cutoff(root, cutoff):
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        lab = Lab(stack, root, cutoff=cutoff)
        lab.start("desk")
        lab.start("recorder")
        return exercise_cutoff_boundaries(lab, cutoff)


if __name__ == "__main__":
    main()
