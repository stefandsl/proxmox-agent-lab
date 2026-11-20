"""Terminal output. Colour and check marks on a real terminal, plain text everywhere else."""

import os
import sys

GREEN, YELLOW, RED, BOLD, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[1m", "\033[0m"


def fancy():
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM", "dumb") != "dumb"


def step(text):
    """One finished step. Example on a terminal:  ✔ [CREATA] VM 9100 pal-app"""
    if fancy():
        return "  %s✔%s %s" % (GREEN, RESET, text.strip())
    return "  " + text.strip()


def warn(text):
    return ("  %s!%s %s" % (YELLOW, RESET, text.strip())) if fancy() else "  " + text.strip()


def title(text):
    return ("%s%s%s" % (BOLD, text, RESET)) if fancy() else text


def header():
    lines = ["", "  Lab agenti su Proxmox VE", "  desktop per agenti, dashboard e accesso MCP in una VM dedicata", ""]
    return "\n".join(title(line) if i == 1 else line for i, line in enumerate(lines))
