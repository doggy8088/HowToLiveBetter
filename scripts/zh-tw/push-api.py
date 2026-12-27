#!/usr/bin/env python3
"""Publish zh-tw / mirror main on the fork through the GitHub API.

Why not `git push`: the credential helper's fine-grained PAT expired
(2026-12) and SSH is unreachable from the sync environment, so sync.sh
publishes through the Git Data API instead (Will, 2026-12-28). Each
local commit is recreated on GitHub from its parent's tree plus the
changed paths, with identical author/committer/message, and the
returned SHA must equal the local SHA before the branch ref moves.
main is mirrored with the fork merge-upstream API (fast-forward),
falling back to a forced ref update if upstream rewrote history.

Auth: $GITHUB_TOKEN if set (needs contents write on the fork);
otherwise the Muse custom.github-pat credential surrogate, when
running inside Muse. Any HTTP 403 or 5xx stops immediately, no retry;
blob/tree/commit creation is idempotent and may retry on network
errors.

Usage:
  push-api.py mirror-main <upstream-sha>
  push-api.py publish-zh-tw     # publish origin/zh-tw..HEAD, if any
"""
import base64, json, os, re, subprocess, sys, urllib.error, urllib.request

API = "https://api.github.com"

class NR(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): raise RuntimeError("redirect refused")

def git(*args, binary=False):
    out = subprocess.run(["git", "-c", "core.quotepath=false", *args],
                         capture_output=True, check=True)
    return out.stdout if binary else out.stdout.decode("utf-8")

def repo_slug():
    url = git("remote", "get-url", "origin").strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        raise SystemExit(f"push-api: cannot parse origin URL {url!r}")
    return m.group(1)

REPO = repo_slug()

def authorize(req):
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        return
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    try:
        from dynamic_credentials import add_surrogate_to_request
    except ImportError:
        raise SystemExit("push-api: no GITHUB_TOKEN and no Muse credential surrogate available")
    add_surrogate_to_request(req, "custom.github-pat", allowed_hosts=["api.github.com"])

def read_json(resp):
    return json.loads(resp.read().decode("utf-8"))

def req(method, path, payload=None, timeout=120):
    data = json.dumps(payload).encode() if payload is not None else None
    idempotent = method == "POST" and ("/git/trees" in path or "/git/blobs" in path or "/git/commits" in path)
    attempts = 3 if idempotent else 1
    last = None
    for _ in range(attempts):
        r = urllib.request.Request(API + path, data=data, method=method,
            headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json"})
        authorize(r)
        try:
            with urllib.request.build_opener(NR()).open(r, timeout=timeout) as resp:
                return resp.status, read_json(resp)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:500]
            if e.code == 403 or e.code >= 500:
                raise SystemExit(f"push-api: STOP HTTP {e.code} on {method} {path}: {body}")
            return e.code, body
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            print(f"push-api: network error on {method} {path}: {e}; retrying (idempotent)", flush=True)
    raise SystemExit(f"push-api: STOP network error persisted on {method} {path}: {last}")

def remote_ref(branch):
    st, resp = req("GET", f"/repos/{REPO}/git/ref/heads/{branch}")
    if st != 200:
        raise SystemExit(f"push-api: STOP get {branch} ref: HTTP {st} {resp}")
    return resp["object"]["sha"]

def mirror_main(upstream_sha):
    if remote_ref("main") == upstream_sha:
        print("push-api: main already mirrored")
        return
    st, resp = req("POST", f"/repos/{REPO}/merge-upstream", {"branch": "main"})
    if st == 200:
        print(f"push-api: main mirrored to {upstream_sha[:7]} (merge-upstream)")
    else:
        # Upstream rewrote history: main is a pure mirror, force the ref.
        print(f"push-api: merge-upstream HTTP {st} ({resp}); forcing main ref", flush=True)
        st, resp = req("PATCH", f"/repos/{REPO}/git/refs/heads/main",
                       {"sha": upstream_sha, "force": True})
        if st != 200:
            raise SystemExit(f"push-api: STOP main ref update: HTTP {st} {resp}")
        print(f"push-api: main mirrored to {upstream_sha[:7]} (forced ref)")
    if remote_ref("main") != upstream_sha:
        raise SystemExit("push-api: STOP main ref does not match upstream after mirror")

def publish_commit(sha):
    parent = git("rev-parse", f"{sha}^").strip()
    parent_tree = git("rev-parse", f"{parent}^{{tree}}").strip()
    local_tree = git("rev-parse", f"{sha}^{{tree}}").strip()
    raw = git("diff", "--name-status", "-z", parent, sha, binary=True).decode("utf-8")
    parts = raw.split("\0")
    entries = []
    i = 0
    while i < len(parts) - 1:
        status = parts[i]; i += 1
        if status.startswith(("R", "C")):
            old, new = parts[i], parts[i + 1]; i += 2
            entries.append(("D", old))
            entries.append(("A", new))
        elif status:
            entries.append((status[0], parts[i])); i += 1
    tree_entries = []
    for status, path in entries:
        if status == "D":
            tree_entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None})
            continue
        mode = git("ls-tree", sha, "--", path).split()[0]
        content = git("cat-file", "blob", f"{sha}:{path}", binary=True)
        st, resp = req("POST", f"/repos/{REPO}/git/blobs",
                       {"content": base64.b64encode(content).decode(), "encoding": "base64"})
        if st != 201:
            raise SystemExit(f"push-api: STOP blob {path}: HTTP {st} {resp}")
        tree_entries.append({"path": path, "mode": mode, "type": "blob", "sha": resp["sha"]})
    st, resp = req("POST", f"/repos/{REPO}/git/trees",
                   {"base_tree": parent_tree, "tree": tree_entries})
    if st != 201:
        raise SystemExit(f"push-api: STOP tree {sha[:7]}: HTTP {st} {resp}")
    if resp["sha"] != local_tree:
        raise SystemExit(f"push-api: STOP tree mismatch {sha[:7]}: api {resp['sha']} != local {local_tree}")
    fmt = "%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B"
    meta = git("show", "-s", f"--format={fmt}", sha)
    an, ae, ad, cn, ce, cd, msg = meta.split("\0", 6)
    st, resp = req("POST", f"/repos/{REPO}/git/commits", {
        "message": msg.rstrip("\n") + "\n",
        "tree": local_tree,
        "parents": [parent],
        "author": {"name": an, "email": ae, "date": ad},
        "committer": {"name": cn, "email": ce, "date": cd},
    })
    if st != 201:
        raise SystemExit(f"push-api: STOP commit {sha[:7]}: HTTP {st} {resp}")
    if resp["sha"] != sha:
        raise SystemExit(f"push-api: STOP commit sha mismatch: api {resp['sha']} != local {sha}")
    print(f"push-api: {sha[:7]} commit object verified on GitHub ({len(tree_entries)} paths)", flush=True)

def publish_zh_tw():
    head = git("rev-parse", "HEAD").strip()
    remote_tip = remote_ref("zh-tw")
    if remote_tip == head:
        print("push-api: zh-tw already published")
        return
    # Unpublished commits, oldest first. The remote tip must be their
    # parent chain root; anything else means divergence — stop.
    try:
        unpublished = git("rev-list", "--reverse", f"{remote_tip}..HEAD").split()
    except subprocess.CalledProcessError:
        raise SystemExit(f"push-api: STOP remote zh-tw {remote_tip[:7]} is not in local history; fetch and reconcile first")
    if not unpublished or unpublished[-1] != head:
        raise SystemExit("push-api: STOP local HEAD does not descend from remote zh-tw")
    for sha in unpublished:
        publish_commit(sha)
    st, resp = req("PATCH", f"/repos/{REPO}/git/refs/heads/zh-tw",
                   {"sha": head, "force": False})
    if st != 200:
        raise SystemExit(f"push-api: STOP zh-tw ref update: HTTP {st} {resp}")
    git("update-ref", "refs/remotes/origin/zh-tw", head)
    print(f"push-api: zh-tw fast-forwarded to {head[:7]} ({len(unpublished)} commit(s))")

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "mirror-main":
        mirror_main(sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "publish-zh-tw":
        publish_zh_tw()
    else:
        raise SystemExit(__doc__)
