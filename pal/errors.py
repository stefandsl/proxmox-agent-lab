"""Exit codes and error types. Each failure class has its own exit code."""

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_BAD_INPUT = 2
EXIT_PERMISSION = 3
EXIT_UNSUPPORTED = 4
EXIT_BLOCKED = 5
EXIT_PROVISION = 6
EXIT_READINESS = 7
EXIT_INTEGRITY = 8
EXIT_LOCKED = 9
EXIT_ROLLBACK_INCOMPLETE = 10

EXIT_NAMES = {
    EXIT_OK: "ok",
    EXIT_INTERNAL: "errore interno",
    EXIT_BAD_INPUT: "input non valido",
    EXIT_PERMISSION: "permessi insufficienti",
    EXIT_UNSUPPORTED: "versione Proxmox VE non supportata",
    EXIT_BLOCKED: "bloccato dal preflight (nessuna modifica eseguita)",
    EXIT_PROVISION: "provisioning fallito",
    EXIT_READINESS: "servizi non pronti",
    EXIT_INTEGRITY: "verifica di integrità fallita",
    EXIT_LOCKED: "un'altra installazione è in corso",
    EXIT_ROLLBACK_INCOMPLETE: "rollback incompleto",
}


class PalError(Exception):
    code = EXIT_INTERNAL

    def __init__(self, message, hint=None):
        super().__init__(message)
        self.hint = hint


class BadInput(PalError):
    code = EXIT_BAD_INPUT


class PermissionProblem(PalError):
    code = EXIT_PERMISSION


class Unsupported(PalError):
    code = EXIT_UNSUPPORTED


class Blocked(PalError):
    code = EXIT_BLOCKED


class ProvisionFailed(PalError):
    code = EXIT_PROVISION


class NotReady(PalError):
    code = EXIT_READINESS


class IntegrityFailed(PalError):
    code = EXIT_INTEGRITY


class Locked(PalError):
    code = EXIT_LOCKED


class RollbackIncomplete(PalError):
    code = EXIT_ROLLBACK_INCOMPLETE
