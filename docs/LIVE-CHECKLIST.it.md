# Lista di controllo per la prova sul nodo reale

Da usare quando Stefan indica il nodo dedicato e apre la prova. Ogni passo dice chi lo fa e cosa conferma.

## A. Cosa serve da Stefan (solo questo)

| # | Dato | Note |
|---|---|---|
| 1 | Nodo dedicato: nome host e accesso root | il nome deve coincidere con `hostname` sul nodo |
| 2 | Token GitHub di sola lettura | **facoltativo** (repository pubblico): solo se servono più di 60 download l'ora |
| 3 | Rete del lab | un bridge isolato già pronto, **oppure** il permesso di farlo creare all'installer (`managed = true`) |
| 4 | Storage per i dischi VM e spazio disponibile | la modalità guidata propone quello con più spazio |
| 5 | Risorse da dedicare | RAM e core per la VM applicazione, numero di desktop contemporanei |
| 6 | Via di accesso dell'operatore | tunnel SSH aperto dal computer dell'operatore verso il nodo (predefinito), oppure rete VPN da aggiungere alle sorgenti permesse |
| 7 | Chiave pubblica SSH dell'operatore | facoltativa |
| 8 | Template Windows preparato e licenziato | solo per il profilo desktop completo |
| 9 | GitHub Actions | fatto: il repository è pubblico e la CI gira a ogni push (servizi reali su Docker) |

## B. Prima di toccare il nodo (sola lettura)

- [ ] `pveversion` mostra 8.1 o successivo.
- [ ] `hostname` corrisponde al nodo indicato da Stefan.
- [ ] `ip route show default` : annotare l'interfaccia di gestione. Non verrà mai usata per i guest.
- [ ] Non esiste `/etc/network/interfaces.new` (nessuna modifica di rete in sospeso). Se esiste: fermarsi e avvisare chi l'ha preparata.

## C. Installazione

- [ ] Launcher scaricato e verificato (comando unico, oppure comando "Piano"; "Credenziale" solo se serve). Il digest risulta `OK`.
- [ ] (Consigliato) Prova su nodo simulato: `mkdir -p /root/prova-lab && /bin/bash -p /root/pal-bootstrap.sh --ref 0a15af3bb0f60cee26f050366be74343070fe2df --simulate /root/prova-lab`.
      Fa le stesse domande della modalità guidata e scrive solo dentro `/root/prova-lab`, compreso il download
      reale dell'immagine cloud (circa 400 MB): così conferma anche che i link fissati nel rilascio rispondono.
      Nota: è la prima volta che il launcher gira davvero come root su Linux. Se si ferma con codice 3 e nomina una
      cartella, non aggirare il controllo: annotare il messaggio e avvisare Stefan.
- [ ] Comando unico eseguito sul nodo reale.
- [ ] Il **piano** corrisponde al perimetro concordato: VMID, rete, storage, eventuali "Modifiche al nodo".
- [ ] Nessun avviso `BLOCCATO`. Se c'è, fermarsi e leggere il suggerimento.
- [ ] Fine installazione: `INSTALLAZIONE COMPLETATA` e tutte le righe `PRONTO` / `VERIFICATO`.

## D. Accettazione (definizione di "installato")

- [ ] Tunnel aperto con il comando stampato a fine installazione (due tratti SSH: computer -> nodo -> VM applicazione),
      login con la password iniziale, cambio password riuscito.
- [ ] Dalla dashboard: **Nuovo computer**, tipo *Desktop Linux leggero*, nome `desk-2`: i passi avanzano, la chiave agente appare una volta.
- [ ] **Apri** `desk-2`: si vede lo schermo e si può usare il mouse.
- [ ] `acceptance` dal nodo: `PAL_ACCEPT_RESULT pass=10 fail=0` e `Esito: tutte le prove superate.`
- [ ] `desk-2`: scrivere un file in `~/workspace`, **Arresta**, **Avvia**: il file c'è ancora.
- [ ] Due desktop in esecuzione insieme.
- [ ] `status` con codice 0.

## E. Riavvio e recupero

- [ ] Riavvio della VM applicazione (`qm reboot VMID`). Dopo 2-3 minuti `status` torna a codice 0 senza interventi.
- [ ] `acceptance` di nuovo dopo il riavvio: `fail=0`.
- [ ] Secondo `install` con lo stesso inventario: tutte le righe `RIUSATA`, nessuna VM nuova, credenziali conservate.
- [ ] `rollback --mode last` in anteprima: l'elenco è quello atteso. Non applicare.
- [ ] (Facoltativo) VM diagnostica usa e getta: crearla con `[[extra_vm]]`, poi `rollback --mode disposable` (anteprima) e
      `rollback --mode disposable --apply --preview-id ID`.
      Verificare che le altre VM del nodo siano intatte.

## F. Cose che solo la prova reale può confermare

Queste parti sono scritte e provate solo su simulatore o backend finto. Vanno osservate con attenzione la prima volta:

1. Creazione della VM con `qm` (import del disco, cloud-init con snippet, chiave host SSH iniettata).
2. Creazione del bridge isolato e NAT, se richiesta.
3. Build delle immagini e avvio dei servizi reali di Screenbox dentro la VM.
4. Patch di isolamento del volume dati (`isolation.volume` nella prova di accettazione).
5. Regole firewall tra desktop e verso il piano di controllo (`isolation.network`).
6. Flusso dello schermo attraverso la console (`viewer.same_session`).
7. Ripartenza automatica dopo il riavvio della VM.
8. Computer su richiesta (solo se `[computers]` è attivo), nell'ordine, fermandosi al primo errore:
   - `systemctl status pal-controller@lab` attivo; `curl -sk https://10.77.0.1:8790/v1/health` risponde `ok` dal nodo;
     `curl -s http://10.77.0.1:8790/v1/health` (in chiaro) non risponde.
   - Dalla VM applicazione la stessa richiesta senza firma riceve 401 per ogni percorso tranne `/v1/health`.
   - Nella dashboard il tipo con template presente è disponibile; uno senza template è grigio con il motivo.
   - **Nuovo computer** di un tipo Linux: la VM nasce nel pool `pal-lab`, con la scheda sul bridge del lab, e si accende.
   - **Apri**: lo schermo arriva (questo conferma che il token può usare `vncproxy` e `vncwebsocket`, piano sezione 5).
   - Con la chiave agente: `screenshot`, `click`, `type` funzionano; un `computer_id` aggiunto viene rifiutato.
   - **Elimina**: la VM sparisce. Una VM creata a mano nello stesso intervallo di VMID non viene toccata.
   - Annotare i nomi dei privilegi che l'installer ha scartato (PVE 9 ne ha rinominati alcuni).
9. Agente ospite e chiavi API (solo con un template che ha l'agente ospite, `docs/PLAN-AGENT-API.md`):
   - Nel clone: `Get-CimInstance Win32_BIOS` (Windows) o `cat /sys/class/dmi/id/product_family` (Linux) mostra i valori `pal-guest`.
   - Dopo il login la scheda del computer dice "Strumenti app attivi" entro un minuto.
   - Con la chiave agente: `desktop` `status`, poi `snapshot --app <app> -i`, poi `click` su un ref; `shell` `whoami`.
   - Da un desktop leggero, `curl http://<VM app>:8091/guest/v1/poll` non risponde (porta chiusa ai desktop).
   - Una chiave API crea un computer con `pal-lab.py create`; una seconda chiave non lo vede; dopo la revoca la prima riceve 401.

10. Correzioni del secondo giro di revisione (`docs/GAUNTLET-AGENT-API-2.md`):
   - Build dell'immagine `gateway` riuscita: la riga noVNC non dà errori e `palgw/static/novnc/core/rfb.js` c'è.
   - Il tunnel a due tratti funziona; sulla VM applicazione `ss -tnp` mostra la connessione verso la porta della console
     da `sshd`, non dal nodo.
   - Aggiornamento di un nodo installato con 0.1.5 e bridge gestito: compare `[RIPARATA] nodo regole del bridge`,
     `iptables -S FORWARD` mostra la regola `ACCEPT` verso la VM applicazione porta 8091, il bridge non è mai sceso.
   - `rollback --mode last` in anteprima dopo l'aggiornamento: il ritorno a 0.1.5 è dichiarato non disponibile.
   - Dopo la cancellazione di `/etc/pal/guest-tls/key.pem` e un nuovo `install`: compare la nota sul certificato del
     canale ospite, il container `gateway` è stato ricreato (`docker ps`, colonna CREATED) e l'agente di un computer
     creato prima torna attivo solo dopo **Reimposta**.

Se una di queste fallisce: `diagnose`, correzione nel repository, nuovo rilascio con commit e digest nuovi, nuova installazione.

## G. Quando fermarsi e chiedere a Stefan

- l'azione necessaria esce dal perimetro dell'inventario;
- c'è rischio per dati esistenti;
- c'è un costo non approvato;
- viene toccata la rete di gestione del nodo;
- serve un intervento fisico o fuori banda.

## H. Cosa consegnare dopo la prova

Inventario reale delle VM (nomi e ID), istruzioni di accesso a dashboard e agenti, esiti di GUI, persistenza, isolamento
e riavvio, versione installata (commit e digest), punto di rollback, problemi rimasti aperti.
