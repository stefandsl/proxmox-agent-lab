"""CLI entry point: python -m pal.controller --config <file>."""

import argparse
import signal
import sys
import threading

from .server import ConfigError, create_server, load_config


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m pal.controller",
        description="PAL Proxmox node controller for on-demand VMs.",
    )
    parser.add_argument("--config", required=True, help="Path to controller config.json")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as err:
        sys.stderr.write("Errore configurazione controller: %s\n" % err)
        return 2

    try:
        server = create_server(config)
    except OSError as err:
        sys.stderr.write("Impossibile avviare il server controller: %s\n" % err)
        return 1

    def _stop(_signum, _frame):
        # shutdown() must not be called on the serve_forever() thread directly.
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _stop)
            except ValueError:
                pass

    host, port = server.server_address[:2]
    sys.stdout.write("pal-controller listening on %s:%d (node=%s)\n" % (host, port, config["node"]))
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        server.controller.wait_all_jobs(timeout=10.0)
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
