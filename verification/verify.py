#!/usr/bin/env python3
"""Hippocrates Athena verification runner (Python standard library only).

Two strictly separated modes:
  citation - network allowed, but ONLY to allowlisted scholarly APIs, and
             submitted code is NEVER executed in this mode.
  code     - submitted Python is executed 2-3 times. In CI this runs inside
             a `--network none` container (see .github/workflows/verify.yml).
             The `local` runner exists only for trusted examples/tests on a
             developer machine; it is not a sandbox for untrusted code.

No secrets are read or needed. Evidence percent is never raised here:
this tool only emits a result record for the ledger to judge.
"""
import argparse, ast, hashlib, json, os, re, subprocess, sys, tempfile, time
import unicodedata, urllib.parse, urllib.request
from difflib import SequenceMatcher
from pathlib import Path

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
MAX_CODE_BYTES = 64_000
MAX_OUTPUT_BYTES = 64_000
MAX_CITATIONS = 12
ALLOWED_HOSTS = {"api.crossref.org", "api.openalex.org", "www.ebi.ac.uk"}
BANNED_IMPORTS = {"socket", "subprocess", "urllib", "requests", "http",
                  "ftplib", "smtplib", "telnetlib", "multiprocessing",
                  "ctypes", "importlib", "pkgutil", "pty", "commands"}
BANNED_CALLS = {"eval", "exec", "compile", "__import__", "input", "breakpoint"}
CONTACT = "chajagakorea@gmail.com"  # public arena contact, for Crossref polite pool


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def similar(a, b):
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


def fetch_json(url, timeout=20):
    host = urllib.parse.urlparse(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"host not allowlisted: {host}")
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": f"hippocrates-athena-verifier/1.0 (mailto:{CONTACT})"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000))


# ---------------------------------------------------------------- citations
def check_citation(c, offline_fixture=None):
    out = {"doi": c.get("doi"), "identity": "pending", "quote": "pending",
           "retraction": "pending", "detail": {}}
    doi = (c.get("doi") or "").strip().lower()
    if not DOI_RE.match(doi):
        out.update(identity="fail", detail={"error": "invalid DOI format"})
        return out
    try:
        if offline_fixture is not None:
            work = offline_fixture.get(doi)
            if work is None:
                out.update(identity="fail", detail={"error": "DOI not in fixture"})
                return out
        else:
            work = fetch_json(
                "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="")
            )["message"]
    except Exception as e:  # network/404: pending, never silently passed
        out["detail"]["error"] = f"crossref lookup failed: {e}"
        return out
    title = (work.get("title") or [""])[0]
    journal = (work.get("container-title") or [""])[0]
    year = None
    for k in ("published", "issued", "created"):
        parts = ((work.get(k) or {}).get("date-parts") or [[None]])[0]
        if parts and parts[0]:
            year = parts[0]; break
    scores = {"title": round(similar(c.get("paper_title", ""), title), 3),
              "journal": round(similar(c.get("journal", ""), journal), 3)}
    out["detail"].update(crossref_title=title, crossref_journal=journal,
                         crossref_year=year, scores=scores)
    ok = scores["title"] >= 0.85 and (not c.get("journal") or scores["journal"] >= 0.6)
    if c.get("year") and year and abs(int(c["year"]) - int(year)) > 1:
        ok = False
    out["identity"] = "pass" if ok else "fail"
    # Retraction / correction signals from Crossref update metadata.
    updates = work.get("update-to") or work.get("updated-by") or []
    types = " ".join(str(u.get("type", "")) for u in updates).lower()
    if "retract" in types:
        out["retraction"] = "retracted"
    elif "correct" in types or "erratum" in types:
        out["retraction"] = "corrected"
    else:
        out["retraction"] = "none-found"
    # Quote check against abstract (Crossref abstract or Europe PMC).
    quote = c.get("quoted_passage") or ""
    if not quote:
        out["quote"] = "missing"
        return out
    abstract = re.sub(r"<[^>]+>", " ", work.get("abstract") or "")
    if not abstract and offline_fixture is None:
        try:
            q = urllib.parse.quote(f'DOI:"{doi}"')
            res = fetch_json("https://www.ebi.ac.uk/europepmc/webservices/rest/"
                             f"search?query={q}&format=json&resultType=core")
            hits = res.get("resultList", {}).get("result", [])
            if hits:
                abstract = hits[0].get("abstractText") or ""
        except Exception as e:
            out["detail"]["abstract_error"] = str(e)
    if not abstract:
        out["quote"] = "pending-no-abstract"  # honest: not checked, not passed
    elif norm(quote) in norm(abstract):
        out["quote"] = "found-normalised"
    else:
        out["quote"] = "not-found"
    return out


# --------------------------------------------------------------------- code
def static_scan(code):
    problems = []
    if len(code.encode()) > MAX_CODE_BYTES:
        problems.append("code too large")
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error: {e}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in BANNED_IMPORTS:
                    problems.append(f"banned import: {a.name}")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] in BANNED_IMPORTS:
                problems.append(f"banned import: {node.module}")
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")
            if name in BANNED_CALLS:
                problems.append(f"banned call: {name}")
            if name in ("system", "popen", "remove", "unlink", "rmdir"):
                problems.append(f"banned call: {name}")
    return problems


def run_once_docker(code_path, timeout):
    cmd = ["docker", "run", "--rm", "--network", "none", "--read-only",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--pids-limit", "64", "--memory", "512m", "--cpus", "1",
           "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
           "-e", "PYTHONHASHSEED=0", "-e", "HOME=/tmp",
           "-v", f"{code_path}:/work/main.py:ro", "-w", "/tmp",
           "python:3.12-slim", "python", "-I", "/work/main.py"]
    return _run(cmd, timeout)


def run_once_local(code_path, timeout):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONHASHSEED": "0",
           "HOME": tempfile.gettempdir()}
    return _run([sys.executable, "-I", str(code_path)], timeout, env=env)


def _run(cmd, timeout, env=None):
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        out = p.stdout[:MAX_OUTPUT_BYTES]
        return {"exit": p.returncode, "stdout": out.decode("utf-8", "replace"),
                "stderr_tail": p.stderr[-2000:].decode("utf-8", "replace"),
                "seconds": round(time.time() - t0, 3)}
    except subprocess.TimeoutExpired:
        return {"exit": "timeout", "stdout": "", "stderr_tail": "",
                "seconds": round(time.time() - t0, 3)}


def check_code(comp, runner="docker", runs=3, timeout=60):
    code = comp.get("code") or ""
    out = {"static_problems": static_scan(code), "runs": [],
           "status": "pending"}
    if out["static_problems"]:
        out["status"] = "rejected-static"
        return out
    if (comp.get("language") or "python").lower() != "python":
        out["status"] = "unsupported-language"  # lane 1 is Python/stdlib only
        return out
    runs = max(2, min(3, runs))
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "main.py"
        p.write_text(code)
        for _ in range(runs):
            r = (run_once_docker(p, timeout) if runner == "docker"
                 else run_once_local(p, timeout))
            r["stdout_sha256"] = hashlib.sha256(r["stdout"].encode()).hexdigest()
            out["runs"].append(r)
    hashes = {r["stdout_sha256"] for r in out["runs"]}
    exits = {str(r["exit"]) for r in out["runs"]}
    expected = comp.get("expected_stdout_contains") or ""
    if exits != {"0"}:
        out["status"] = "failed"
    elif len(hashes) > 1:
        out["status"] = "non-deterministic"
    elif expected and expected not in out["runs"][0]["stdout"]:
        out["status"] = "output-mismatch"
    else:
        out["status"] = "reproduced"
    return out


# --------------------------------------------------------------------- main
def verify(request, mode="all", runner="docker", runs=3, timeout=60,
           offline_fixture=None):
    result = {"id": request.get("id"), "debate_id": request.get("debate_id"),
              "mode": mode, "citations": [], "computation": None,
              "note": "Result record only. Evidence percent moves in the "
                      "ledger, not here; 100% is not verified."}
    if mode in ("all", "citation"):
        cits = (request.get("citations") or [])[:MAX_CITATIONS]
        result["citations"] = [check_citation(c, offline_fixture) for c in cits]
    if mode in ("all", "code") and request.get("computation"):
        result["computation"] = check_code(request["computation"], runner,
                                           runs, timeout)
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("request")
    ap.add_argument("--mode", choices=["all", "citation", "code"], default="all")
    ap.add_argument("--runner", choices=["docker", "local"], default="docker",
                    help="local is for trusted examples only, not a sandbox")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--offline-fixture", help="JSON {doi: crossref-work} for tests")
    ap.add_argument("--out")
    a = ap.parse_args()
    request = json.loads(Path(a.request).read_text())
    fixture = json.loads(Path(a.offline_fixture).read_text()) if a.offline_fixture else None
    result = verify(request, a.mode, a.runner, a.runs, a.timeout, fixture)
    text = json.dumps(result, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    bad = any(c["identity"] == "fail" or c["quote"] == "not-found"
              or c["retraction"] == "retracted" for c in result["citations"])
    bad = bad or (result["computation"] or {}).get("status") in (
        "failed", "non-deterministic", "output-mismatch", "rejected-static")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
