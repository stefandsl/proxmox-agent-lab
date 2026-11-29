"""Command line of the installer engine. The launcher (bootstrap.sh) calls this."""

import argparse
import json
import os
import sys
import uuid

from . import __version__, guided, inventory, ops, preflight, term
from .backend import LiveRunner, Pve
from .errors import (EXIT_BLOCKED, EXIT_INTERNAL, EXIT_NAMES, EXIT_OK, EXIT_READINESS, BadInput, Blocked, PalError, PermissionProblem)
from .provision import Installer
from .state import State

DEFAULT_STATE_ROOT = "/var/lib/proxmox-agent-lab"
DEFAULT_INVENTORY = "/root/pal-inventory.toml"
HERE = os.path.dirname(os.path.abspath(__file__))


def _say(text=""):
    print(text, flush=True)


def _err(text):
    print(text, file=sys.stderr, flush=True)


def _ask(question):
    """Ask on a terminal. Return None when nobody can answer (no terminal, or input closed)."""
    if not sys.stdin.isatty():
        return None
    try:
        return input(question).strip()
    except EOFError:
        return None


def build_parser():
    p = argparse.ArgumentParser(prog="pal", description="Installer del lab agenti su Proxmox VE.")
    p.add_argument("--inventory", default=os.environ.get("PAL_INVENTORY", DEFAULT_INVENTORY), help="file inventario (TOML)")
    p.add_argument("--state-root", default=os.environ.get("PAL_STATE_ROOT", DEFAULT_STATE_ROOT))
    p.add_argument("--simulate", metavar="DIR", default=None,
                   help="usa un nodo simulato in DIR. Solo per prove e addestramento: non tocca Proxmox.")
    p.add_argument("--release", default=os.environ.get("PAL_RELEASE", "dev"))
    p.add_argument("--payload", default=os.environ.get("PAL_PAYLOAD", ""))
    p.add_argument("--lock", default=os.environ.get("PAL_LOCK", os.path.join(os.path.dirname(HERE), "lock", "upstream.lock.json")))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="mostra cosa verrebbe fatto, senza modificare nulla")
    ins = sub.add_parser("install", help="esegue il piano")
    ins.add_argument("--plan-id", default=None, help="identificativo stampato da 'plan'")
    ins.add_argument("--yes", action="store_true", help="non chiedere conferma (richiede --plan-id)")
    sub.add_parser("status", help="stato delle risorse e dei servizi")
    sub.add_parser("diagnose", help="raccoglie un rapporto di diagnosi (sola lettura)")
    cred = sub.add_parser("credentials", help="mostra come fare il primo accesso alla dashboard")
    cred.add_argument("--reset", action="store_true", help="genera una nuova password iniziale (password dimenticata)")
    sub.add_parser("acceptance", help="prova di accettazione deterministica: agente, vista, persistenza, isolamento, reset")
    rb = sub.add_parser("rollback", help="anteprima o esecuzione di un rollback")
    rb.add_argument("--mode", choices=("last", "disposable", "purge"), default="last")
    rb.add_argument("--apply", action="store_true", help="esegue. Senza questa opzione mostra solo l'anteprima.")
    rb.add_argument("--preview-id", default="", help="identificativo stampato dall'anteprima: conferma che l'elenco è quello letto")
    rb.add_argument("--erase-user-data", action="store_true", help="conferma la cancellazione definitiva dei dati utente")
    rb.add_argument("--confirm", default="", help="nome dell'installazione, obbligatorio con --mode purge --apply")
    sub.add_parser("guided", help="modalità guidata: domande, piano, installazione")
    sub.add_parser("init", help="scrive solo l'inventario, con le stesse domande della modalità guidata")
    sub.add_parser("version")
    return p


def _runner(args):
    if args.simulate:
        from .sim import SimRunner
        if args.inventory == DEFAULT_INVENTORY:
            # A rehearsal never reads or writes the inventory of the real installation.
            args.inventory = os.path.join(args.simulate, "inventory.toml")
        return SimRunner(args.simulate)
    if os.environ.get("PAL_SIMULATE"):
        raise BadInput("PAL_SIMULATE è impostata ma manca --simulate: la simulazione va chiesta in modo esplicito.")
    return LiveRunner()


def _is_root(runner):
    if runner.simulated:
        return bool(runner._load().get("is_root", True))
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _context(args, need_lock_file=False):
    runner = _runner(args)
    if runner.simulated:
        _say("*** SIMULAZIONE: nodo simulato in %s. Nessun Proxmox reale viene letto o modificato. ***" % args.simulate)
        if args.state_root == DEFAULT_STATE_ROOT:
            # A simulation never writes into the live state directory.
            args.state_root = os.path.join(args.simulate, "state")
    if not _is_root(runner):
        raise PermissionProblem("Questo comando va eseguito come root sul nodo Proxmox.", hint="Aprire la shell root del nodo e ripetere il comando.")
    inv = inventory.load(args.inventory)
    pve = Pve(runner)
    state = State(args.state_root, inv["deployment"])
    lock = {}
    if need_lock_file:
        try:
            with open(args.lock, "r", encoding="utf-8") as fh:
                lock = json.load(fh)
        except (OSError, ValueError) as err:
            raise BadInput("Lockfile delle dipendenze non leggibile (%s): %s" % (args.lock, err))
    return runner, pve, inv, state, lock


def _facts(pve, inv, runner):
    facts = preflight.collect_facts(pve, inv, True)
    facts["ip_forward"] = runner.run(["cat", "/proc/sys/net/ipv4/ip_forward"]).out.strip()
    if facts["ip_forward"] == "0":
        # The managed bridge turns on forwarding for its two interfaces only, not the global switch. Lab traffic is
        # then forwarded although ip_forward reads 0 (a false W_NO_FORWARDING on the first real node).
        uplink = inv["network"].get("uplink") or inv["target"]["management_bridge"]
        per_if = [runner.run(["cat", "/proc/sys/net/ipv4/conf/%s/forwarding" % name]).out.strip()
                  for name in (inv["network"]["bridge"], uplink)]
        if per_if == ["1", "1"]:
            facts["ip_forward"] = "1"
    return facts


def _plan(pve, inv, state, runner, release):
    facts = _facts(pve, inv, runner)
    manifest = state.load()
    findings = preflight.evaluate(inv, facts, manifest)
    return facts, preflight.build_plan(inv, facts, manifest, findings, release)


def cmd_plan(args):
    runner, pve, inv, state, _ = _context(args)
    _, plan = _plan(pve, inv, state, runner, args.release)
    _say(preflight.render_plan(plan, runner.simulated))
    if plan["blocked"]:
        return EXIT_BLOCKED
    _say("")
    _say("Per eseguire questo piano:  install --plan-id %s" % plan["plan_id"])
    return EXIT_OK


def cmd_install(args):
    runner, pve, inv, state, lock = _context(args, need_lock_file=True)
    if not args.payload or not os.path.isfile(args.payload):
        raise BadInput("Payload del rilascio non trovato. Avviare l'installazione tramite bootstrap.sh.")
    if args.yes and not args.plan_id:
        raise BadInput("--yes richiede --plan-id: eseguire prima 'plan' e riportare l'identificativo.")
    with state.lock():
        facts, plan = _plan(pve, inv, state, runner, args.release)
        _say(preflight.render_plan(plan, runner.simulated))
        if plan["blocked"]:
            return EXIT_BLOCKED
        if args.plan_id:
            if args.plan_id != plan["plan_id"]:
                raise Blocked("Il piano è cambiato rispetto a quello approvato (%s, ora %s)." % (args.plan_id, plan["plan_id"]),
                              hint="Rileggere il piano qui sopra e ripetere install con il nuovo identificativo.")
        else:
            answer = _ask("\nPer procedere digitare il nome del nodo (%s): " % inv["node"])
            if answer is None:
                raise BadInput("Esecuzione non interattiva: serve --plan-id (stampato da 'plan').")
            if answer != inv["node"]:
                _say("Conferma non valida. Nessuna modifica eseguita.")
                return EXIT_BLOCKED
        results = _execute(args, runner, pve, inv, state, lock, facts, plan)
    _handover(inv, state, facts, results)
    return EXIT_OK


def _execute(args, runner, pve, inv, state, lock, facts, plan):
    _say("")
    _say(term.title("Esecuzione del piano %s ..." % plan["plan_id"]))
    sleep = (lambda s: None) if runner.simulated else None
    installer = Installer(pve, inv, state, args.release, lock, args.payload, **({"sleep": sleep} if sleep else {}))
    return installer.run(facts)


def _handover(inv, state, facts, results):
    mgmt = facts["networks"].get(inv["management_bridge"], {})
    node_address = mgmt.get("address") or facts["hostname"]
    _say(ops.handover(inv, state, results, node_address, os.environ.get("PAL_ENTRY", "pal")))


def cmd_guided(args):
    """One command for the whole job, in the style of the Proxmox community helper scripts."""
    runner = _runner(args)
    _say(term.header())
    if runner.simulated:
        _say("*** SIMULAZIONE: nodo simulato in %s. Nessun Proxmox reale viene letto o modificato. ***" % args.simulate)
    if not _is_root(runner):
        raise PermissionProblem("Questo comando va eseguito come root sul nodo Proxmox.", hint="Aprire la shell root del nodo e ripetere il comando.")
    if not args.payload or not os.path.isfile(args.payload):
        raise BadInput("Payload del rilascio non trovato. Avviare l'installazione tramite bootstrap.sh.")
    ui = getattr(args, "ui", None) or guided.pick_ui()
    try:
        guided.run(Pve(runner), args.inventory, ui)
    except guided.Cancelled:
        _say("Annullato. Nessuna modifica eseguita.")
        return EXIT_OK
    if args.command == "init":
        _say("Inventario scritto in %s. Passo successivo: plan." % args.inventory)
        return EXIT_OK
    inv = inventory.load(args.inventory)
    pve = Pve(runner)
    if runner.simulated and args.state_root == DEFAULT_STATE_ROOT:
        args.state_root = os.path.join(args.simulate, "state")
    state = State(args.state_root, inv["deployment"])
    try:
        with open(args.lock, "r", encoding="utf-8") as fh:
            lock = json.load(fh)
    except (OSError, ValueError) as err:
        raise BadInput("Lockfile delle dipendenze non leggibile (%s): %s" % (args.lock, err))
    with state.lock():
        facts, plan = _plan(pve, inv, state, runner, args.release)
        _say(preflight.render_plan(plan, runner.simulated))
        if plan["blocked"]:
            return EXIT_BLOCKED
        try:
            go = ui.yesno("Il piano è pronto (id %s).\nProcedere con l'installazione?" % plan["plan_id"], True)
        except guided.Cancelled:
            go = False
        if not go:
            _say("Installazione non avviata. Per eseguirla più tardi: install --plan-id %s --yes" % plan["plan_id"])
            return EXIT_OK
        results = _execute(args, runner, pve, inv, state, lock, facts, plan)
    _handover(inv, state, facts, results)
    return EXIT_OK


def cmd_status(args):
    runner, pve, inv, state, _ = _context(args)
    code, text = ops.status(pve, inv, state, _facts(pve, inv, runner))
    _say(text)
    return code


def cmd_diagnose(args):
    runner, pve, inv, state, _ = _context(args)
    _say(ops.diagnose(pve, inv, state, _facts(pve, inv, runner)))
    return EXIT_OK


def cmd_credentials(args):
    _, pve, inv, state, _ = _context(args)
    _say(ops.credentials(pve, inv, state, args.reset))
    return EXIT_OK


def cmd_acceptance(args):
    _, pve, inv, state, _ = _context(args)
    _say("Prova di accettazione in corso (crea due desktop usa e getta, pochi minuti) ...")
    passed, text = ops.acceptance(pve, inv, state)
    _say(text.rstrip())
    _say("")
    _say("Esito: %s" % ("tutte le prove superate." if passed else "almeno una prova non superata. Eseguire 'diagnose'."))
    return EXIT_OK if passed else EXIT_READINESS


def cmd_rollback(args):
    runner, pve, inv, state, _ = _context(args)
    with state.lock():
        facts = _facts(pve, inv, runner)
        plan = ops.rollback_plan(inv, state, facts, args.mode)
        _say(ops.render_rollback(plan, runner.simulated))
        preview_id = ops.rollback_id(plan)
        if not args.apply:
            _say("")
            _say("Questa era solo l'anteprima: nulla è stato modificato. Id anteprima: %s" % preview_id)
            _say("Per eseguire proprio questo elenco aggiungere: --apply --preview-id %s" % preview_id)
            return EXIT_OK
        if args.preview_id:
            if args.preview_id != preview_id:
                raise Blocked("L'elenco è cambiato rispetto all'anteprima approvata (%s, ora %s)." % (args.preview_id, preview_id),
                              hint="Rileggere l'elenco qui sopra e ripetere con il nuovo identificativo.")
        else:
            answer = _ask("\nPer eseguire questo elenco digitare ESEGUI: ")
            if answer is None:
                raise BadInput("--apply richiede --preview-id: eseguire prima l'anteprima e riportare il suo identificativo.")
            if answer != "ESEGUI":
                _say("Conferma non valida. Nessuna modifica eseguita.")
                return EXIT_BLOCKED
        if args.mode == "purge" and args.confirm != inv["deployment"]:
            raise BadInput("La rimozione completa richiede --confirm %s." % inv["deployment"])
        if not plan["objects"]:
            # A refused release switch is not a successful rollback (review round 3, #7).
            return EXIT_BLOCKED if plan.get("refused") else EXIT_OK
        removed, kept = ops.rollback_apply(pve, inv, state, plan, args.erase_user_data, uuid.uuid4().hex[:12])
    _say("")
    _say("Rollback eseguito: %d oggetti rimossi o ripristinati." % len(removed))
    if kept:
        _say("Stato e registro conservati in %s" % kept)
    return EXIT_OK


COMMANDS = {"plan": cmd_plan, "install": cmd_install, "status": cmd_status, "diagnose": cmd_diagnose,
            "credentials": cmd_credentials, "acceptance": cmd_acceptance, "rollback": cmd_rollback, "init": cmd_guided, "guided": cmd_guided}


def main(argv=None, ui=None):
    args = build_parser().parse_args(argv)
    args.ui = ui
    if args.command == "version":
        _say("proxmox-agent-lab %s (rilascio %s)" % (__version__, args.release))
        return EXIT_OK
    try:
        return COMMANDS[args.command](args)
    except PalError as err:
        _err("")
        _err("ERRORE (%s): %s" % (EXIT_NAMES.get(err.code, "errore"), err))
        if err.hint:
            _err("  -> %s" % err.hint)
        _err("Codice di uscita: %d" % err.code)
        return err.code
    except KeyboardInterrupt:
        _err("\nInterrotto. Rieseguire lo stesso comando: l'installer riprende da dove si era fermato.")
        return EXIT_INTERNAL
