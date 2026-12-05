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
    def __init__(self, stack, root, port=0):
        self.root = root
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
        env = dict(os.environ, WORKSHOP_TRIAL_ROLE=role, WORKSHOP_TRIAL_PEER=self.url(peer))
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


def call(base, path, payload=None, *, status=200, **query):
    url = base + path + ("?" + urlencode(query) if query else "")
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=body, headers=dict(JSON_HEADERS))
    try:
        response = urlopen(request, timeout=12)
    except HTTPError as error:
        response = error
    with response:
        result = json.load(response)
        if response.code != status:
            raise AssertionError((path, status, response.code, result))
        return result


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
    return {"desk_audition": audition, "recorder_ordinary_seal": seal, "desk_delivery": film}


def stop_application(signum, frame):
    raise SystemExit(0)


def main():
    parser = argparse.ArgumentParser(description="Local two-node workshop fixture")
    parser.add_argument("mode", choices=("serve", "demo", "verify"))
    parser.add_argument("--host", choices=(LOOPBACK,), default=LOOPBACK)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if args.mode == "verify":
        subprocess.run([sys.executable, "-B", "check_project.py"], check=True)
    signal.signal(signal.SIGTERM, stop_application)
    with TemporaryDirectory(prefix="workshop-lab-") as directory, ExitStack() as stack:
        lab = Lab(stack, Path(directory), args.port)
        lab.start("desk")
        lab.start("recorder")
        if args.mode == "serve":
            print(json.dumps({role: lab.url(role) for role in lab.relays}), flush=True)
            Event().wait()
        else:
            report = exercise(lab)
            print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
