"""Local-only release review console. Not an authenticated production system."""
import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from analysis_report import configured_model
from releases import ReleaseStore, evaluate
from market_replay import MARKET_MODES, PROFILES, evaluate_market
from analysis_report import review_notes

CSS = """
*{box-sizing:border-box}body{margin:0;background:#0c111b;color:#e1e8f4;font:15px system-ui}
main{max-width:1100px;margin:36px auto;padding:0 22px}header{border-bottom:1px solid #273349;padding-bottom:20px}
h1{font-size:29px;margin:0 0 4px}h2{font-size:18px;margin-top:0}p{line-height:1.55;color:#aebbd0}
a{color:#75c3ff}section{background:#141e2c;border:1px solid #273349;border-radius:12px;padding:20px;margin:18px 0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px}
.metric{background:#192538;padding:14px;border-radius:8px}.metric strong{display:block;font-size:24px;margin-top:5px}
label{display:block;color:#aebbd0;margin:9px 0 4px}input,select,textarea,button{font:inherit;border-radius:6px;padding:10px;border:1px solid #40516b;background:#0c111b;color:#e1e8f4}
input,select,textarea{width:100%}button{background:#2c83d2;border:0;font-weight:600;cursor:pointer;margin-top:12px}
button[value=REJECTED]{background:#633c40}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:10px;border-bottom:1px solid #273349}
.pass{color:#62d7ab}.fail{color:#ff8f95}.muted{color:#aebbd0}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;color:#aebbd0}
small{color:#aebbd0}code{overflow-wrap:anywhere} .status{font-weight:700;font-size:22px}
"""


def esc(value):
    return html.escape(str(value), quote=True)


def page(body):
    return f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>TradeGuard</title><style>{CSS}</style></head><body><main><header><h1><a href="/" style="color:inherit;text-decoration:none">TradeGuard</a></h1><p>Execution release review / replay simulation</p></header>{body}<p><small>Local simulation only. Approval records a review, not a deployment. Measured JVM timing is optional; modeled latency is separate.</small></p></main></body></html>'


def home(store, historical_archive=None):
    rows = "".join(f'<tr><td><a href="/release/{r["id"]}">{r["id"][:12]}</a></td><td>{esc(r["created"])}</td><td>{esc(r["state"])}</td></tr>' for r in store.list())
    options = "".join(f'<option>{m}</option>' for m in MARKET_MODES)
    scenarios = '<option value="interleaved">Lifecycle stress</option>' + "".join(f'<option value="{p}">{p.title()} market (simulated)</option>' for p in PROFILES)
    historical_fields = ""
    if historical_archive is not None:
        scenarios += '<option value="historical-lobster">Historical LOBSTER Level 1</option>'
        historical_fields = '<div><label for="offset">Historical start row (zero-based)</label><input id="offset" name="offset" type="number" min="0" max="1999999" value="0"></div><div><label for="count">Historical quote count</label><input id="count" name="count" type="number" min="1" max="100000" value="1000"></div>'
    return page(f'<section><h2>Run regression replay</h2><form method="post" action="/run"><div class="grid"><div><label for="mode">Candidate</label><select id="mode" name="mode">{options}</select></div><div><label for="profile">Workload</label><select id="profile" name="profile">{scenarios}</select></div><div><label for="orders">Orders</label><input id="orders" name="orders" type="number" min="1" max="1000" value="100" required></div><div><label for="seed">Seed</label><input id="seed" name="seed" type="number" value="42" required></div>{historical_fields}</div><label><input type="checkbox" name="benchmark" value="yes" style="width:auto"> Measure JVM performance (market workloads only)</label><button>Run replay</button></form></section><section><h2>Release history</h2><table><thead><tr><th>Run</th><th>Created (UTC)</th><th>Status</th></tr></thead><tbody>{rows or "<tr><td colspan=3>No runs yet</td></tr>"}</tbody></table></section>')


def detail(record):
    report, notes = record["report"], record["notes"]
    state = record["state"]
    gates = "".join(f'<tr><td>{esc(name.replace("_", " "))}</td><td class="{"pass" if passed else "fail"}">{"PASS" if passed else "FAIL"}</td></tr>' for name, passed in report["gates"].items())
    latency = report["simulated_latency_us"]
    metrics = [("Events", report["events"]), ("Behavior differences", report["difference_count"]),
               ("Invariant failures", report["invariant_failure_count"]), ("Modeled p95 change", f'{latency["change_percent"]}%')]
    cards = "".join(f'<div class="metric">{esc(label)}<strong>{esc(value)}</strong></div>' for label, value in metrics)
    form = ""
    if state == "REVIEW_REQUIRED":
        form = f'<section><h2>Human decision</h2><form method="post" action="/review/{record["id"]}"><input type="hidden" name="hash" value="{record["report_hash"]}"><label for="reviewer">Reviewer</label><input id="reviewer" name="reviewer" maxlength="100" required><label for="reason">Review rationale</label><textarea id="reason" name="reason" maxlength="2000" required></textarea><button name="decision" value="APPROVED">Approve simulation</button> <button name="decision" value="REJECTED">Reject</button></form></section>'
    elif record["review"]:
        form = f'<section><h2>Recorded review</h2><pre>{esc(json.dumps(record["review"], indent=2))}</pre></section>'
    else:
        form = '<section><h2>Release blocked</h2><p>Resolve the failed checks and run a new replay. Approval is disabled.</p></section>'
    market = ""
    if "market" in report:
        market = f'<section><h2>Market replay</h2><p>{esc(report["identity"]["quote_source"])} / {esc(report["identity"]["profile"])}</p><pre>{esc(json.dumps(report["market"], indent=2))}</pre></section>'
    if "performance" in report:
        perf = report["performance"]
        rows = "".join(f'<tr><td>{esc(key)}</td><td>{perf["baseline"][key]:,.1f}</td><td>{perf["candidate"][key]:,.1f}</td></tr>' for key in ("p50_ns","p95_ns","p99_ns","events_per_second","heap_delta_bytes","gc_count","gc_millis"))
        market += f'<section><h2>Measured JVM performance</h2><p>{esc(perf["scope"])}. Median across {perf["forks"]} independent JVM forks.</p><table><tr><th>Metric</th><th>Baseline</th><th>Candidate</th></tr>{rows}</table><p>{esc(perf["heap_note"])}</p></section>'
    advisory = notes.get("advisory", notes.get("model_error", "No model configured. Deterministic evidence is available."))
    structured = ""
    if "structured_analysis" in notes:
        analysis = notes["structured_analysis"]
        findings = "".join(
            f'<tr><td>{esc(f["gate"].replace("_", " "))}</td><td>{esc(f["hypothesis"])}</td>'
            f'<td><pre>{esc(json.dumps(f["evidence"], indent=2))}</pre></td><td>{esc(f["next_test"])}</td></tr>'
            for f in analysis["findings"])
        tests = "".join(f'<li>{esc(test)}</li>' for test in analysis["review_tests"])
        metadata = notes["model_metadata"]
        structured = f'<section><h2>Validated AI advisory</h2><p>{esc(metadata["provider"])} / {esc(metadata["model"])} · {esc(metadata["latency_ms"])} ms</p><p>Hypotheses in suggested priority order; metrics come directly from deterministic evidence.</p><table><tr><th>Failed gate</th><th>Hypothesis</th><th>Observed metrics</th><th>Next test</th></tr>{findings or "<tr><td colspan=4>No failed gates</td></tr>"}</table><h3>Additional review tests</h3><ul>{tests}</ul></section>' 
    return page(f'<p><a href="/">All runs</a> / {esc(report["candidate"])}</p><section><div class="status {"fail" if state in ("BLOCKED","REJECTED") else "pass" if state=="APPROVED" else ""}">{esc(state)}</div><p>Run {record["id"][:12]} · seed {report["identity"]["seed"]}</p><div class="grid">{cards}</div></section><section><h2>Deterministic gates</h2><table>{gates}</table></section><section><h2>Review notes</h2><p>{esc(notes["summary"])}</p><p><small>{esc(notes["source"])}</small></p><p>{esc(advisory)}</p></section>{structured}{form}{market}<section><h2>Replay evidence</h2><p>Report SHA-256: <code>{record["report_hash"]}</code></p><p><a href="/api/releases/{record["id"]}">Full JSON evidence</a></p><pre>{esc(json.dumps(report["identity"], indent=2))}</pre><h3>First five differences</h3><pre>{esc(json.dumps(report["differences"][:5], indent=2))}</pre></section>')


def make_server(store, port=8080, model=None, *, historical_archive=None):
    class Handler(BaseHTTPRequestHandler):
        def respond(self, body, status=200, content_type="text/html; charset=utf-8"):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, release_id):
            self.send_response(303)
            self.send_header("Location", "/release/" + release_id)
            self.end_headers()

        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path == "/":
                    self.respond(home(store, historical_archive))
                elif path.startswith("/release/"):
                    self.respond(detail(store.get(path.split("/")[-1])))
                elif path.startswith("/api/releases/"):
                    self.respond(json.dumps(store.get(path.split("/")[-1])), content_type="application/json")
                else:
                    self.respond(page("<p>Not found</p>"), 404)
            except KeyError:
                self.respond(page("<p>Release not found</p>"), 404)
            except ValueError:
                self.respond(page("<p>Evidence integrity check failed</p>"), 409)

        def do_POST(self):
            try:
                # A browser cross-origin form must not trigger local review actions.
                origin = self.headers.get("Origin")
                if origin and origin != "http://" + self.headers.get("Host", ""):
                    self.respond(page("<p>Invalid origin</p>"), 403)
                    return
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192:
                    raise ValueError("Invalid form size")
                data = parse_qs(self.rfile.read(size).decode(), strict_parsing=True)
                def field(name):
                    return data[name][0]
                if self.path == "/run":
                    mode, orders, seed = field("mode"), int(field("orders")), int(field("seed"))
                    profile = data.get("profile", ["interleaved"])[0]
                    benchmark = data.get("benchmark", ["no"])[0] == "yes"
                    if profile == "interleaved":
                        if benchmark:
                            raise ValueError("Select a market workload for measured benchmarking")
                        if mode in ("drop-ack", "late-fill"):
                            raise ValueError("Select a market workload for this fault mode")
                        report, notes = evaluate(mode, orders, seed, model)
                    elif profile == "historical-lobster":
                        if historical_archive is None:
                            raise ValueError("Historical archive is not configured")
                        report = evaluate_market(mode, orders, seed, benchmark=benchmark, lobster_zip=historical_archive,
                                                 historical_offset=int(data.get("offset", ["0"])[0]),
                                                 historical_count=int(data.get("count", ["1000"])[0]))
                        notes = review_notes(report, model)
                    else:
                        report = evaluate_market(mode, orders, seed, profile, benchmark=benchmark)
                        notes = review_notes(report, model)
                    self.redirect(store.save(report, notes))
                elif self.path.startswith("/review/"):
                    release_id = self.path.split("/")[-1]
                    store.review(release_id, field("reviewer"), field("reason"), field("decision"), field("hash"))
                    self.redirect(release_id)
                else:
                    self.respond(page("<p>Not found</p>"), 404)
            except (KeyError, ValueError) as exc:
                self.respond(page(f"<p>{esc(exc)}</p><a href='/'>Return to runs</a>"), 400)
            except Exception:
                self.respond(page("<p>Replay failed; no release was recorded.</p>"), 500)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="tradeguard.sqlite3")
    parser.add_argument("--lobster-zip", help="Trusted local LOBSTER Level 1 archive")
    args = parser.parse_args()
    server = make_server(ReleaseStore(args.db), args.port, configured_model(), historical_archive=args.lobster_zip)
    print(f"TradeGuard: http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
