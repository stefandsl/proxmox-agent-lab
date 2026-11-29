#!/usr/bin/env python3
"""Release tooling.

  build     Build the payload deterministically from tracked files, stamp its
            digest into bootstrap.sh and write releases/<version>/manifest.json.
  commands  After the release commit is pushed: print the exact operator
            commands for that commit and write them into README.it.md,
            README.md, its translations and the live checklist.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OWNER_REPO = "stefandsl/proxmox-agent-lab"
FIXED_MTIME = 1767225600  # 2026-01-01T00:00:00Z, so equal inputs give equal bytes
PAYLOAD_ROOTS = ("pal/", "guest/", "lock/")
PAYLOAD_FILES = ("VERSION", "LICENSE", "NOTICE.md", "inventory.example.toml")
TEXT_SUFFIXES = (".py", ".sh", ".yml", ".yaml", ".json", ".toml", ".md", ".txt", ".html", ".css", ".js", ".lock", ".service", ".conf")
BEGIN, END = "<!-- BEGIN GENERATED COMMANDS -->", "<!-- END GENERATED COMMANDS -->"

# Front pages: file -> (release line, digest line, introduction of the command). The command itself is the same.
FRONT_PAGES = {
    "README.md": (
        "Release **%s**, commit `%s`",
        "SHA-256 of `bootstrap.sh`: `%s`",
        "Paste this in the root shell of the node. It downloads the launcher from this public repository (no token),\n"
        "checks its digest and starts the guided questions. Nothing is created before you approve the plan."),
    "README.ro.md": (
        "Versiunea **%s**, commit `%s`",
        "SHA-256 pentru `bootstrap.sh`: `%s`",
        "Lipiți comanda în shell-ul root al nodului. Ea descarcă lansatorul din acest depozit public (fără token),\n"
        "îi verifică amprenta și pornește întrebările ghidate. Nimic nu este creat înainte să aprobați planul."),
    "README.ru.md": (
        "Выпуск **%s**, коммит `%s`",
        "SHA-256 файла `bootstrap.sh`: `%s`",
        "Вставьте команду в оболочку root на узле. Она скачивает загрузчик из этого открытого репозитория (без токена),\n"
        "проверяет его хеш и запускает пошаговые вопросы. До утверждения плана ничего не создаётся."),
    "README.ja.md": (
        "リリース **%s**、コミット `%s`",
        "`bootstrap.sh` の SHA-256: `%s`",
        "このコマンドをノードの root シェルに貼り付けます。公開リポジトリからランチャーを取得し(トークン不要)、\n"
        "ダイジェストを検証してから、対話形式の質問を開始します。プランを承認するまで、何も作成されません。"),
}


def git(*args):
    return subprocess.run(["git", "-C", REPO, *args], check=True, capture_output=True, text=True).stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def version():
    with open(os.path.join(REPO, "VERSION"), encoding="utf-8") as fh:
        return fh.read().strip()


def payload_members():
    tracked = [p for p in git("ls-files").splitlines() if p]
    chosen = [p for p in tracked if p.startswith(PAYLOAD_ROOTS) or p in PAYLOAD_FILES]
    missing = [p for p in PAYLOAD_FILES if p not in tracked]
    if missing:
        sys.exit("Not tracked by git: %s" % ", ".join(missing))
    return sorted(chosen)


REQUIRED_MEMBERS = ("pal/cli.py", "pal/provision.py", "pal/guided.py", "guest/setup.sh", "guest/firewall.sh", "guest/health.sh",
                    "guest/acceptance.sh", "guest/compose/docker-compose.yml", "guest/gateway/Dockerfile", "guest/gateway/palgw/app.py",
                    "guest/gateway/requirements.lock", "guest/patches/apply.py", "guest/systemd/pal-firewall.service", "lock/upstream.lock.json")


def build_payload(dest):
    missing = [m for m in REQUIRED_MEMBERS if m not in payload_members()]
    if missing:
        sys.exit("Payload would miss required files (not tracked by git?): %s" % ", ".join(missing))
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for rel in payload_members():
            path = os.path.join(REPO, rel)
            with open(path, "rb") as fh:
                data = fh.read()
            if (rel.endswith(TEXT_SUFFIXES) or rel == "LICENSE") and b"\r\n" in data:
                sys.exit("CRLF line endings in %s. Convert to LF before a release." % rel)
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mtime = FIXED_MTIME
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            info.mode = 0o755 if (rel.endswith(".sh") or data.startswith(b"#!")) else 0o644
            tar.addfile(info, io.BytesIO(data))
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as out:
        with gzip.GzipFile(filename="", fileobj=out, mode="wb", mtime=0, compresslevel=9) as gz:
            gz.write(raw.getvalue())
    return len(payload_members())


def stamp_bootstrap(ver, digest, payload_rel):
    path = os.path.join(REPO, "bootstrap.sh")
    with open(path, encoding="utf-8", newline="") as fh:
        text = fh.read()
    for key, value in (("PAL_VERSION", ver), ("PAL_PAYLOAD_SHA256", digest), ("PAL_PAYLOAD_PATH", payload_rel)):
        text, count = re.subn(r'^%s="[^"]*"$' % key, '%s="%s"' % (key, value), text, count=1, flags=re.M)
        if count != 1:
            sys.exit("Stamp line for %s not found in bootstrap.sh" % key)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def cmd_build(_args):
    ver = version()
    dirty = [ln for ln in git("status", "--porcelain").splitlines()
             if ln[3:].startswith(PAYLOAD_ROOTS) or ln[3:] in PAYLOAD_FILES]
    if dirty:
        sys.exit("Commit payload sources first. Uncommitted:\n  " + "\n  ".join(dirty))
    payload_rel = "releases/%s/pal-payload.tar.gz" % ver
    payload = os.path.join(REPO, payload_rel)
    count = build_payload(payload)
    digest = sha256(payload)
    stamp_bootstrap(ver, digest, payload_rel)
    launcher = sha256(os.path.join(REPO, "bootstrap.sh"))
    manifest = {"version": ver, "payload_path": payload_rel, "payload_sha256": digest, "payload_files": count,
                "payload_bytes": os.path.getsize(payload), "launcher_path": "bootstrap.sh", "launcher_sha256": launcher,
                "built_from_commit": git("rev-parse", "HEAD").strip()}
    with open(os.path.join(REPO, "releases", ver, "manifest.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print(json.dumps(manifest, indent=2, sort_keys=True))
    print("\nNext: git add -A && git commit -m 'Release %s' && git push, then: release.py commands --ref <commit>" % ver)


def operator_commands(ref, launcher_sha):
    url = "https://api.github.com/repos/%s/contents/bootstrap.sh?ref=%s" % (OWNER_REPO, ref)
    # The repository is public: the download needs no token. When the optional credential file exists it is used
    # (a private fork, or many installs from one address).
    fetch = ("curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 "
             "$([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) "
             "--header 'Accept: application/vnd.github.raw+json' "
             "--output /root/pal-bootstrap.sh '%s' "
             "&& echo '%s  /root/pal-bootstrap.sh' | sha256sum --check --strict -" % (url, launcher_sha))
    # /bin/bash -p: fixed interpreter, and no function or start-up file is taken from the environment.
    run = "/bin/bash -p /root/pal-bootstrap.sh --ref %s" % ref
    credential = ("install -d -m 700 /root/.config/pal && ( umask 077; read -rsp 'Token GitHub di sola lettura: ' T && echo "
                  "&& printf 'header = \"Authorization: Bearer %s\"\\n' \"$T\" > /root/.config/pal/github.curlrc )")
    return {
        "credential": credential,
        "guided": "%s \\\n  && %s" % (fetch, run),
        "plan": "%s \\\n  && %s plan" % (fetch, run),
        "install": "%s \\\n  && %s install --plan-id ID_DEL_PIANO --yes" % (fetch, run),
        "run_prefix": run,
    }


def cmd_commands(args):
    ver = version()
    ref = args.ref or git("rev-parse", "HEAD").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        sys.exit("--ref must be a full commit id")
    launcher = hashlib.sha256(git_bytes("show", "%s:bootstrap.sh" % ref)).hexdigest()
    manifest = json.loads(git("show", "%s:releases/%s/manifest.json" % (ref, ver)))
    if manifest["launcher_sha256"] != launcher:
        sys.exit("bootstrap.sh at %s does not match the release manifest. Rebuild the release." % ref[:12])
    payload = hashlib.sha256(git_bytes("show", "%s:%s" % (ref, manifest["payload_path"]))).hexdigest()
    if payload != manifest["payload_sha256"]:
        sys.exit("Payload at %s does not match the release manifest." % ref[:12])
    if git("rev-parse", "HEAD").strip() == ref and not git("status", "--porcelain").strip():
        fresh = os.path.join(REPO, "tmp", "payload-check.tar.gz")
        build_payload(fresh)
        if sha256(fresh) != payload:
            sys.exit("The committed payload is older than the sources at %s. Run 'release.py build' and commit again." % ref[:12])
    cmds = operator_commands(ref, launcher)
    record = {"version": ver, "ref": ref, "launcher_sha256": launcher, "payload_sha256": payload,
              "repository": OWNER_REPO, "commands": cmds}
    with open(os.path.join(REPO, "releases", ver, "RELEASE.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump(record, fh, indent=2, sort_keys=True)
        fh.write("\n")
    block = "\n".join([
        BEGIN,
        "Rilascio **%s** - commit `%s`" % (ver, ref),
        "",
        "Digest SHA-256 di `bootstrap.sh`: `%s`" % launcher,
        "",
        "### Comando unico (modalità guidata)",
        "",
        "Incollare nella shell root del nodo. Scarica il launcher dal repository pubblico, ne verifica il digest e avvia",
        "le domande guidate. Nessun token richiesto.",
        "",
        "```bash", cmds["guided"], "```",
        "",
        "### Comandi separati (senza domande, con inventario già pronto)",
        "",
        "Credenziale, facoltativa (repository privato, oppure più di 60 download l'ora dallo stesso indirizzo):",
        "",
        "```bash", cmds["credential"], "```",
        "",
        "Piano (non modifica nulla):",
        "",
        "```bash", cmds["plan"], "```",
        "",
        "Installazione. Sostituire `ID_DEL_PIANO` con l'identificativo stampato dal piano:",
        "",
        "```bash", cmds["install"], "```",
        END,
    ])
    readme = os.path.join(REPO, "README.it.md")
    if os.path.isfile(readme):
        with open(readme, encoding="utf-8") as fh:
            text = fh.read()
        if BEGIN in text and END in text:
            previous = re.search(r"commit `([0-9a-f]{40})`", text[text.index(BEGIN):text.index(END)])
            text = text[:text.index(BEGIN)] + block + text[text.index(END) + len(END):]
            # Every example in the guide carries the real commit, so the operator never has to fill it in.
            text = text.replace("--ref COMMIT", "--ref %s" % ref)
            if previous and previous.group(1) != ref:
                text = text.replace(previous.group(1), ref)
            with open(readme, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            print("README.it.md updated.")
            # The front page of the repository and its translations show the same release: one command.
            for name, (release_line, digest_line, intro) in FRONT_PAGES.items():
                front = os.path.join(REPO, name)
                if not os.path.isfile(front):
                    continue
                with open(front, encoding="utf-8") as fh:
                    page = fh.read()
                if BEGIN in page and END in page:
                    block_front = "\n".join([
                        BEGIN,
                        release_line % (ver, ref),
                        "",
                        digest_line % launcher,
                        "",
                        intro,
                        "",
                        "```bash", cmds["guided"], "```",
                        END,
                    ])
                    with open(front, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(page[:page.index(BEGIN)] + block_front + page[page.index(END) + len(END):])
                    print("%s updated." % name)
            # The live checklist quotes the same command: keep its commit in step with the guide.
            checklist = os.path.join(REPO, "docs", "LIVE-CHECKLIST.it.md")
            if previous and previous.group(1) != ref and os.path.isfile(checklist):
                with open(checklist, encoding="utf-8") as fh:
                    body = fh.read()
                if previous.group(1) in body:
                    with open(checklist, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(body.replace(previous.group(1), ref))
                    print("docs/LIVE-CHECKLIST.it.md updated.")
    print(block)


def git_bytes(*args):
    return subprocess.run(["git", "-C", REPO, *args], check=True, capture_output=True).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("build")
    cmds = sub.add_parser("commands")
    cmds.add_argument("--ref", default="")
    args = parser.parse_args()
    {"build": cmd_build, "commands": cmd_commands}[args.command](args)


if __name__ == "__main__":
    main()
