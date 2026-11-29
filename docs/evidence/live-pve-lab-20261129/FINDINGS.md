# Live run on pve-lab (Hyper-V nested Proxmox VE 9.3.1), release 0.1.12
(Working notes of the run. The numbered table in `docs/TEST-REPORT.md` section 14 is the reference.)

1. Rehearsal (`--simulate`, checklist C step 2) cannot finish outside the tests.
   - Without `--inventory`, the rehearsal reads `<sim dir>/inventory.toml`, which only guided mode writes. The checklist
     command has no inventory and no hint.
   - The simulator answers 404 for every download a test did not preload, so `install` always stops at
     "Download fallito ... Il nodo deve raggiungere Internet", which is false and misleading.
   - Fix: a fresh rehearsal now downloads the real public files into the simulation folder (never outside it);
     tests keep stand-ins. Checklist note added. Tests: `RehearsalDownloads` (3).

2. BLOCKER in 0.1.11 and 0.1.12: every real install stops at the image step,
   `AttributeError: 'LiveRunner' object has no attribute 'node_path'`. The 0.1.11 CI fix put `node_path` on `Pve`
   instead of `LiveRunner`. Tests drive only the simulator, so nothing caught it. The node kept the bridge vmbr1, the
   snippets content and the installer SSH key (all recorded by the installer).
   - Fix: `node_path` on `LiveRunner`. New test `LiveRunnerMatchesSimulator`: every public runner member the engine
     uses must exist on the real runner (fails on 0.1.12, passes with the fix).

3. False warning W_NO_FORWARDING after the installer made the managed bridge. The bridge script turns on forwarding
   per interface (vmbr0 and vmbr1 = 1); the check reads only the global `ip_forward` (0). Guests do reach the Internet.

4. UI: cards side by side did not line up (no description = buttons 30 px higher). Fixed in style.css.
5. UI: the viewer page scrolled sideways at 1024 px (+24 px) and cut off "Torna alla dashboard"; the grid column was
   sized by the one-line context text. Fixed (one minmax(0,1fr) column, ellipsis). CI browser run now checks 1024 px.
6. Verified on the real node (no change needed): mouse and keyboard reach the desktop through the viewer; desktops
   have Internet; agent key shown once; forced password change on first login.

7. Acceptance failed halfway when fewer than 2 desktop slots were free (desk-1 and desk-2 running, max 3). Fix: a
   capacity check first, `setup.capacity` names the running desktops and says to stop one; nothing is created.
8. After `qm reboot` of the application VM, Screenbox recovered the desktops with the 1280x720 default (the real screen
   is 1280x800, as the container environment says). Shown on the cards and in the agents' manage tool. Fix: upstream
   patch 0005 reads SCREEN_WIDTH/SCREEN_HEIGHT from the container environment on recovery.
