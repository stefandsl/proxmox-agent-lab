# Lab agenti su Proxmox VE - guida dell'operatore

[English](README.md) | **Italiano** | [Română](README.ro.md) | [Русский](README.ru.md) | [日本語](README.ja.md)

Questa guida è per chi installa e gestisce il lab. Non serve conoscere Docker.
Ogni comando indica **dove** va eseguito e **cosa** deve apparire.

## 1. Cosa si ottiene

Un comando, incollato nella shell del nodo Proxmox, crea:

- una **VM applicazione** (Debian 13) con Docker, il backend dei desktop, la dashboard e l'endpoint per gli agenti;
- un **primo desktop di prova** (`desk-1`), già pronto;
- una **dashboard** con login, dalla quale si creano altri desktop con il pulsante **Nuovo computer**
  (e, se attivati, anche VM Proxmox complete: capitolo 11).

Due tipi di risorsa, da non confondere:

| Nome nella dashboard | Che cos'è | Dove gira |
|---|---|---|
| **VM Proxmox (QEMU)** | macchina virtuale creata dall'installer | sul nodo Proxmox |
| **Desktop in container Docker** | un desktop Linux con browser, per un agente | dentro la VM applicazione |

Ogni desktop ha **una sola chiave agente**. Con quella chiave un agente vede e usa solo il suo desktop.

## 2. Prima di cominciare

Servono:

1. Il nodo Proxmox VE **dedicato al lab**, versione 8.1 o successiva (anche 9.x), con accesso root alla shell.
2. Niente da GitHub: il repository è pubblico, il download non chiede token. Facoltativo: un token di sola lettura
   (fine-grained, solo `stefandsl/proxmox-agent-lab`, `Contents: Read-only`) se il repository tornasse privato o se
   dallo stesso indirizzo partono più di 60 download l'ora. Si crea con il comando "Credenziale" qui sotto.
3. Il **digest SHA-256** di `bootstrap.sh` del rilascio (è scritto qui sotto, nel blocco dei comandi).
4. Uscita verso Internet per la VM (pacchetti e immagini). Se il nodo non ha ancora una rete isolata per il lab,
   l'installer può crearla: vedere il capitolo 9.

Tutti i comandi di questa guida si eseguono **nella shell root del nodo Proxmox**, salvo dove è scritto "dal proprio computer".

## 3. Installazione

<!-- BEGIN GENERATED COMMANDS -->
Rilascio **0.1.21** - commit `d0af96b5e0a9d71acfde044d084ce8f38a31145a`

Digest SHA-256 di `bootstrap.sh`: `0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f`

### Comando unico (modalità guidata)

Incollare nella shell root del nodo. Scarica il launcher dal repository pubblico, ne verifica il digest e avvia
le domande guidate. Nessun token richiesto.

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=d0af96b5e0a9d71acfde044d084ce8f38a31145a' && echo '0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a
```

### Comandi separati (senza domande, con inventario già pronto)

Credenziale, facoltativa (repository privato, oppure più di 60 download l'ora dallo stesso indirizzo):

```bash
install -d -m 700 /root/.config/pal && ( umask 077; read -rsp 'Token GitHub di sola lettura: ' T && echo && printf 'header = "Authorization: Bearer %s"\n' "$T" > /root/.config/pal/github.curlrc )
```

Piano (non modifica nulla):

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=d0af96b5e0a9d71acfde044d084ce8f38a31145a' && echo '0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a plan
```

Installazione. Sostituire `ID_DEL_PIANO` con l'identificativo stampato dal piano:

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=d0af96b5e0a9d71acfde044d084ce8f38a31145a' && echo '0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a install --plan-id ID_DEL_PIANO --yes
```
<!-- END GENERATED COMMANDS -->

### Cosa succede con il comando unico

1. Se esiste il token facoltativo (`/root/.config/pal/github.curlrc`) lo usa; altrimenti scarica senza credenziali.
2. Scarica `bootstrap.sh` e ne controlla il digest. Se il digest non corrisponde, **non esegue nulla**.
3. Chiede: *Procedere?* poi *Usare le impostazioni predefinite?*
   - **Sì**: usa i valori letti dal nodo (primo VMID libero, storage con più spazio, rete del lab).
   - **No**: chiede i valori uno per uno (VMID, RAM, disco, rete, storage).
4. Mostra il **piano**: cosa crea, cosa riusa, quanta RAM e disco servono. Fino a qui **non è stata creata nessuna VM e la
   rete del nodo non è stata toccata**. Sono stati scritti solo i file dell'installer (`/opt/proxmox-agent-lab`) e l'inventario.
   Leggere il piano con attenzione: è l'ultimo punto in cui fermarsi senza conseguenze.
5. Chiede conferma ed esegue. La prima installazione dura circa 15-30 minuti (costruisce l'immagine del desktop).

### Cosa appare quando è andata bene

```text
INSTALLAZIONE COMPLETATA

Esito per risorsa:
  CREATA    VM 9100 pal-app (VM applicazione)
  CREATA    stack applicazione nella VM pal-app (credenziali generate nella VM)
  PRONTO    servizio backend
  PRONTO    servizio endpoint agenti (autenticazione verificata)
  PRONTO    servizio dashboard (login verificato)
  PRONTO    desktop desk-1 (container desktop, non una VM)
  VERIFICATO accesso console dal nodo
```

Subito sotto c'è il comando del tunnel, già pronto da copiare.

## 4. Primo accesso alla dashboard

**Dal proprio computer** (non dal nodo), aprire un tunnel SSH. Il comando esatto è stampato a fine installazione. Esempio
(installazione `lab`):

```bash
ssh -o ExitOnForwardFailure=yes -L 18080:127.0.0.1:18080 root@INDIRIZZO-DEL-NODO 'ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 -o UserKnownHostsFile=/var/lib/proxmox-agent-lab/lab/known_hosts -i /var/lib/proxmox-agent-lab/lab/keys/installer_ed25519 -L 127.0.0.1:18080:10.77.0.10:8080 pal@10.77.0.10'
```

Lasciare aperta quella finestra e aprire nel browser `http://localhost:18080/`.

Sono due tratti SSH: dal proprio computer al nodo, poi dal nodo alla VM applicazione, con la chiave dell'installer e la
chiave host della VM già verificata. Il traffico della dashboard (password, chiavi API) non passa mai in chiaro sulla
rete del lab, dove ci sono anche i computer su richiesta. Non usare il vecchio tunnel diretto verso `10.77.0.10:8080`.

Un tunnel alla volta per nodo: il tratto interno occupa la porta 18080 del nodo. Se un secondo operatore lo apre, il
comando si ferma subito con un errore di porta occupata; chiudere prima l'altro tunnel.

La password iniziale si legge **sul nodo**:

```bash
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a credentials
```

Risposta:

```text
username=operator
primo_accesso=xxxxx-xxxxx-xxxxx-xxxxx
```

Al primo accesso la dashboard chiede di scegliere una password personale (almeno 12 caratteri).
Da quel momento la password iniziale non vale più.

**Password dimenticata:** sul nodo eseguire lo stesso comando con `credentials --reset`. Genera una nuova password iniziale e chiude tutte le sessioni.

## 5. Usare il lab

| Voglio... | Come |
|---|---|
| creare un desktop | **Nuovo computer**, tipo *Desktop Linux leggero*, scegliere un nome. Si vedono i passi di avanzamento. Alla fine appare la chiave agente: **copiarla subito**, non si può rileggere. |
| guardare o comandare un desktop | **Apri**. È la stessa sessione che vede l'agente. Mouse e tastiera sono attivi. |
| collegare un agente | **Accesso agente**. Endpoint `http://localhost:18080/mcp`, intestazione `X-API-Key: <chiave>`. C'è la configurazione MCP pronta da copiare. |
| fermare un desktop | **Arresta**. I file su disco restano. La memoria RAM **non** viene conservata: i programmi aperti si chiudono. |
| riavviarlo | **Avvia**. Stessi file di prima. |
| salvare i file importanti | **Esporta**. Copia la cartella `~/workspace` tra i **File esportati**, fuori dal desktop. |
| ripartire da zero | **Reset**. Cancella tutti i file del desktop e lo ricrea pulito. I file esportati restano. La chiave agente resta valida. |
| eliminare un desktop | **Elimina**. Cancella desktop, file e chiave. I file esportati restano. |

Regola da ricordare: **ciò che sta in `~/workspace` e viene esportato, si conserva. Il resto sparisce con Reset o Elimina.**

Due desktop possono lavorare insieme. Il limite è scritto in alto nella dashboard (per esempio "2 attivi su 3").

## 6. Controllare che tutto funzioni

Sul nodo (i comandi qui sotto contengono già il commit di questo rilascio):

```bash
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a status       # stato di VM e servizi. Codice 0 = tutto bene
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a acceptance   # prova completa: agente, vista, persistenza, isolamento, reset
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a diagnose     # rapporto dettagliato, sola lettura
```

`acceptance` crea due desktop usa e getta, li prova e li elimina. Dura pochi minuti. Va bene solo se compaiono **tutte e due** le righe
`PAL_ACCEPT_RESULT pass=10 fail=0` e `Esito: tutte le prove superate.` (codice di uscita 0).

Dove sono i log:

- sul nodo: `/var/lib/proxmox-agent-lab/NOME/logs/`, dove NOME è il nome dell'installazione (`[deployment] name` nell'inventario, predefinito `lab`)
- nella VM: `sudo journalctl -u pal-stack` e `sudo docker compose -p pal logs`

Accesso amministrativo alla VM, indipendente dalla dashboard (dal nodo): il comando esatto è stampato a fine installazione.

## 7. Se qualcosa va storto

**Regola generale: rieseguire lo stesso comando di installazione.** L'installer riprende da dove si era fermato,
riusa ciò che è sano e ripara il resto. Alla fine dice, per ogni risorsa, se è stata *riusata*, *riparata* o *creata*.

| Messaggio | Significato | Cosa fare |
|---|---|---|
| `Il payload non corrisponde al digest` | il file scaricato non è quello del rilascio | non eseguire nulla, avvisare Stefan |
| `GitHub ha rifiutato la credenziale (HTTP 401)` | token errato o scaduto | ricreare `/root/.config/pal/github.curlrc` (comando "Credenziale") |
| `E_NODE_MISMATCH` | il comando è su un altro nodo | usare il nodo del lab |
| `E_VMID_OCCUPIED` | il VMID è di un'altra macchina | scegliere un VMID libero. L'installer non tocca risorse non sue |
| `E_BRIDGE_PRODUCTION_ROUTE` | il bridge scelto porta la rete di produzione | usare un bridge isolato (capitolo 9) |
| `E_STORAGE_SPACE`, `E_MEMORY` | risorse insufficienti | ridurre disco o RAM nell'inventario |
| `E_NETWORK_PENDING` | ci sono modifiche di rete non applicate sul nodo | **fermarsi**. Farle controllare da chi le ha preparate: applicarle alla cieca può scollegare il nodo |
| `no-egress` | la VM non raggiunge Internet | controllare NAT e DNS della rete del lab (capitolo 9), poi rieseguire |
| `Un'altra installazione usa già...` | c'è un'altra esecuzione in corso | attendere che finisca |

Codici di uscita: `0` ok, `2` dati errati, `3` permessi o credenziale, `4` nodo non adatto (versione di Proxmox non supportata,
strumenti mancanti o host che non è un nodo Proxmox: leggere il messaggio sopra il codice),
`5` bloccato prima di ogni modifica, `6` provisioning fallito, `7` servizi non pronti, `8` verifica di integrità fallita,
`9` altra installazione in corso, `10` rollback incompleto.

## 8. Rollback

Il rollback si fa in **due passi**. Primo passo: l'anteprima, cioè l'elenco esatto di ciò che toccherebbe, con un **id anteprima**.
Secondo passo: lo stesso comando con `--apply --preview-id ID`. Se nel frattempo l'elenco è cambiato, il comando si rifiuta.
Senza `--apply` non cambia nulla.

```bash
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a rollback --mode last          # anteprima: annulla l'ultima modifica
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a rollback --mode disposable    # anteprima: solo le VM usa e getta
/bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a rollback --mode purge         # anteprima: rimozione completa
```

- `last` annulla l'ultima esecuzione: torna al rilascio precedente, oppure rimuove le VM create dall'ultima esecuzione.
- Se l'operazione **cancellerebbe dati degli utenti**, si ferma e lo dice. Per confermare serve `--erase-user-data`.
- `purge` rimuove tutto ciò che l'installer ha creato, comprese le eventuali modifiche al nodo (bridge del lab, snippet).
  Richiede `--apply --preview-id ID --erase-user-data --confirm NOME` (NOME è il nome dell'installazione, predefinito `lab`).
- Le macchine che non appartengono a questa installazione non vengono mai toccate.
- Stato e registro restano in `/var/lib/proxmox-agent-lab/` come prova, anche dopo un rollback incompleto.

## 9. Rete del lab

Il lab usa un **bridge isolato**: i guest del lab escono verso Internet, ma non raggiungono il nodo né le reti private.

**Caso A - il nodo ha già un bridge per il lab.** La modalità guidata propone un bridge senza gateway e fuori dalla rotta di default.
Questo **non basta** a dire che è isolato: prima di approvare il piano, controllare che il bridge non abbia porte fisiche verso altre reti
(il piano avvisa con `W_BRIDGE_HAS_PORTS`). In caso di dubbio scegliere il Caso B.

**Caso B - il nodo ha solo `vmbr0`.** La modalità guidata propone di creare il bridge (per esempio `vmbr1`, rete `10.77.0.0/24`).
L'installer:

- aggiunge **un solo blocco marcato** in fondo a `/etc/network/interfaces` e ne tiene una copia;
- attiva **solo** il nuovo bridge (`ifup vmbr1`). Le interfacce esistenti non vengono toccate;
- installa `/usr/local/sbin/pal-lab-net-lab` con le regole: NAT in uscita, nessun accesso dal lab al nodo o alle reti private;
- se l'attivazione fallisce, ripristina il file originale.

Tutto questo appare nel piano, alla voce **Modifiche al nodo**, prima di essere eseguito. `rollback --mode purge` lo annulla.

Con un inventario scritto a mano, il Caso B si chiede con `managed = true` nella sezione `[network]`.

## 10. Installazione senza domande

Per ripetere un'installazione identica: copiare `inventory.example.toml` in `/root/pal-inventory.toml`, adattarlo,
poi usare i comandi separati `plan` e `install --plan-id ... --yes` (capitolo 3).
L'inventario definisce il perimetro: l'installer tocca solo ciò che è scritto lì.

Prova su un nodo simulato, senza toccare Proxmox (utile per esercitarsi):

```bash
mkdir -p /root/prova-lab && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a --simulate /root/prova-lab
```

Serve il launcher già scaricato e verificato (capitolo 3). La prova scrive tutto dentro `/root/prova-lab`, inventario compreso:
non tocca `/root/pal-inventory.toml` né lo stato dell'installazione vera.

## 11. Computer su richiesta (VM Proxmox dalla dashboard)

Con questa funzione il pulsante **Nuovo computer** crea una **vera VM Proxmox** sul nodo, clonata da un template.
La VM usa CPU, RAM e disco del server. Si vede e si comanda dal browser, e ha la sua chiave agente come i desktop.

> Stato: provato su un nodo Proxmox VE 9.3 reale (29/11) con un template Ubuntu 24.04 e l'agente ospite.
> Non ancora provato con un template Windows. Dettagli: `docs/TEST-REPORT.md`, sezione 14.

### Come funziona

- Sul nodo gira un piccolo servizio, il **controller** (`pal-controller@NOME`), con un utente di sistema senza privilegi.
- Il controller usa un token Proxmox che può agire **solo** dentro il pool `pal-NOME`: non vede e non tocca le altre VM.
- La dashboard chiede al controller di creare, accendere, spegnere e cancellare. Ogni richiesta è firmata.
  La dashboard e gli agenti non hanno mai una credenziale Proxmox.
- Una quota (numero di computer, CPU, RAM, disco) impedisce che un clic riempia il server.

### Attivarla

1. Preparare un **template** per ogni tipo di computer (vedi sotto). Annotare il VMID di ogni template.
2. Nell'inventario aggiungere la sezione `[computers]` e una voce `[[computer_type]]` per ogni template
   (esempio commentato in `inventory.example.toml`).
3. Eseguire `plan`: nel gruppo **Computer su richiesta** compaiono pool, utente, ruoli, token, permessi, servizio e regola
   firewall che verranno creati. Poi `install --plan-id ... --yes`.

`rollback --mode purge` cancella i computer di questa installazione e tutto ciò che il gruppo ha creato.

### Preparare i template

Regole comuni: una sola scheda di rete, **già sul bridge del lab** (per esempio `qm set VMID --net0 virtio,bridge=vmbr1`:
Proxmox rifiuta di clonare un template collegato a un altro bridge, perché il controller può usare solo quello del lab),
disco su `vm_disks`, VM convertita in template (`qm template VMID`). Per preparare il template con Internet, usare
prima un altro bridge e spostare la scheda sul bridge del lab subito prima di `qm template`. Non serve un server VNC nel sistema: lo schermo arriva dalla console di Proxmox.

| Tipo | Come prepararlo | Attenzione |
|---|---|---|
| Linux | installare una distribuzione con desktop (per esempio Debian con Xfce), login automatico, poi convertire in template | nessuna |
| Windows | installare Windows con i driver VirtIO, attivare la licenza, impostare il login automatico se serve all'agente | serve una licenza valida per ogni copia |
| Android | installare Android-x86 o Bliss OS in una VM con BIOS SeaBIOS e scheda video `std` | la grafica è lenta senza GPU |
| macOS | costruito dal proprietario con OSX-PROXMOX, **meglio su un nodo nuovo** | la licenza Apple permette macOS solo su hardware Apple. Lo script di OSX-PROXMOX modifica avvio, driver e pacchetti del nodo e lo riavvia da solo |

iOS non è disponibile: nessun emulatore esegue iOS su questo hardware.

### Usarla

- **Nuovo computer**: scegliere il tipo. Una scheda grigia dice perché non è disponibile (template mancante, quota piena).
- **Apri**: schermo nel browser con mouse e tastiera. **Ctrl+Alt+Canc** è un pulsante in alto.
- **Spegni** è uno spegnimento immediato. **Reset** ricrea la VM dal template: i dati della VM vanno persi.
- **Accesso agente**: stessa configurazione MCP dei desktop. Strumenti dell'agente:
  - sempre: `screenshot`, `click`, `move`, `drag`, `scroll`, `type`, `key`, `wait`, `status`, `power`.
    Lo screenshot è ridotto a massimo 1280x800 e tutte le coordinate si riferiscono a quell'immagine;
  - quando l'**agente ospite** della VM è collegato (scheda: "Strumenti app attivi"): `desktop` (agent-desktop: legge
    l'albero di accessibilità delle app e agisce sugli elementi) e `shell` (un comando come l'utente della VM).

### Workspace e chat con l'agente

Dalla dashboard, **Workspace** apre una pagina con tre parti: a sinistra l'elenco dei computer e dei desktop, al centro
lo schermo in diretta di quello scelto, a destra la chat con l'agente.

1. **Impostazioni agente**: incollare una chiave API di Anthropic (`sk-ant-...`) e scegliere il modello. Si fa una volta.
   La chiave resta nella VM applicazione: la pagina mostra solo le ultime quattro lettere.
2. Scegliere un computer acceso e scrivere il compito, per esempio "apri il browser e cerca il meteo di Milano".
3. L'agente guarda lo schermo e usa mouse e tastiera. Ogni azione compare nella chat e lo schermo si vede in diretta.
   **Ferma** lo interrompe subito. Mouse e tastiera dell'operatore restano attivi.
4. **Nuova chat** cancella la conversazione di quel computer. Anche **Reset** ed **Elimina** la cancellano.

Da sapere:

- La chat funziona sui computer (VM Proxmox). Sui desktop leggeri la pagina mostra solo lo schermo.
- **Dati che escono dal lab**: le schermate del computer scelto e il testo della chat vanno all'API di Anthropic.
  Non usare la chat su un computer che mostra dati che non devono uscire.
- L'agente della chat ha solo gli strumenti dello schermo di quel computer: niente `shell`, niente accensione o
  spegnimento, nessun altro computer.
- La VM applicazione deve raggiungere `api.anthropic.com` sulla porta 443.
- La conversazione vive in memoria: un riavvio della console la cancella. Il costo delle richieste è sul conto
  Anthropic della chiave.

### Ridimensionare un computer

**Ridimensiona**, sulla scheda del computer nella dashboard e nella barra del Workspace, cambia CPU, RAM e disco.

| Sistema del computer | CPU e RAM | Disco |
|---|---|---|
| Linux | subito, mentre il computer è acceso | subito, solo in crescita |
| Windows, Android, macOS | alla prossima accensione: **Spegni**, poi **Accendi** | subito, solo in crescita |
| Qualsiasi, se spento | alla prossima accensione | subito, solo in crescita |

Da sapere:

- La finestra dice, per ogni voce, se è **in uso da subito** o se aspetta **Spegni e poi Accendi**. Un riavvio fatto
  da dentro il computer non basta: la VM deve spegnersi davvero.
- Valgono le quote del lab: la finestra mostra il massimo per quel computer. La RAM si indica in GB interi.
- Il disco non si riduce mai: ridurlo cancellerebbe dati.
- Un computer Linux creato prima della versione 0.1.21 si prepara con un solo **Spegni** e **Accendi** dopo il primo
  ridimensionamento. Da lì in poi cambia a caldo.
- Dentro il computer: la RAM nuova si vede subito. Le CPU nuove le attiva la regola udev che `guest-tools/linux/install.sh`
  mette nel template; il disco lo allarga l'agente ospite (`growpart` e `resize2fs`), se l'utente del desktop ha `sudo`
  senza password. Se manca una di queste due cose la finestra lo dice, e basta un riavvio del sistema del computer.
- La **riduzione** della RAM a caldo dipende dal sistema del computer: Linux restituisce solo la memoria che riesce
  a svuotare. Quando non basta, Proxmox tiene la riduzione per la prossima accensione e la finestra lo dice.
- Subito dopo una modifica la scheda può mostrare i valori vecchi per una decina di secondi.
- Sostituire un template (cancellare e ricreare lo stesso VMID) toglie il permesso del lab su quel template:
  rieseguire lo stesso comando `install`, che lo rimette.
- Solo l'operatore ridimensiona: una chiave agente non può farlo.

### Agente ospite nei template (facoltativo, consigliato)

Con l'agente ospite l'agente AI usa le app per nome di pulsante o di campo, non solo per coordinate: è molto più affidabile.
Si installa **una volta nel template**; ogni clone riceve da solo il suo token, l'indirizzo della console e l'impronta
del suo certificato (nei dati SMBIOS della VM). La VM non apre nessuna porta: è l'agente ospite che contatta la console
sulla porta 8091, solo in HTTPS e solo verso quel certificato. Così un'altra VM del lab non può fingersi la console.

1. Scaricare agent-desktop 1.3.1 di Vercel dalla pagina
   [releases](https://github.com/vercel-labs/agent-desktop/releases/tag/v1.3.1): per Windows
   `agent-desktop-v1.3.1-x86_64-pc-windows-msvc.tar.gz`, per Linux `agent-desktop-v1.3.1-x86_64-unknown-linux-gnu.tar.gz`.
   L'installatore controlla l'impronta SHA-256 e si rifiuta se non corrisponde.
2. Copiare nella VM del template la cartella `guest-tools/windows` oppure `guest-tools/linux` di questo repository.
3. Windows, PowerShell come amministratore:
   `powershell -ExecutionPolicy Bypass -File install.ps1 -User <utente> -Archive <archivio>`
   Linux (Ubuntu 24.04 o successivo), come root: `bash install.sh <utente> <archivio>`
4. Accesso automatico dell'utente consigliato: l'agente ospite parte al login.
5. Spegnere e convertire in template. Per le macchine create prima, fare **Reset** (ricevono un token nuovo).

Senza agente ospite la VM funziona lo stesso: restano gli strumenti dello schermo.

### Accesso per agenti e script (chiavi API)

Nella sezione **Chiavi API** si crea una chiave per un agente o uno script. La chiave:

- crea computer (fino alla quota del lab), li accende, spegne, ricrea ed elimina, e usa tutti i loro strumenti;
- vede e tocca **solo i computer che ha creato**; i computer creati dalla dashboard le restano invisibili;
- si mostra una sola volta e si revoca con un clic (smette subito di funzionare). Ogni sua azione va nel registro.

Tre modi di usarla:

| Modo | Indirizzo | Per chi |
|---|---|---|
| MCP | `/fleet/mcp`, intestazione `Authorization: Bearer <chiave>` | agenti AI (Claude, Codex, Gemini, ...) |
| API | `/fleet/v1/...` | programmi |
| CLI | `pal-lab.py` (link nella sezione Chiavi API) | persone al terminale |

Esempio con la CLI (la chiave sta in un file privato, mai nella riga di comando):

```bash
PAL_LAB_URL=http://localhost:18080 python3 pal-lab.py --key-file ~/.pal-lab-key create win-2 --type windows
PAL_LAB_URL=http://localhost:18080 python3 pal-lab.py --key-file ~/.pal-lab-key app win-2 snapshot --app Notepad -i --compact
```

### Indirizzi di rete dei computer (facoltativo)

Con `ip_range = ["10.77.0.100", "10.77.0.199"]` nella sezione `[computers]` il controller dà a ogni computer un
indirizzo libero di quell'intervallo con cloud-init (Linux: cloud-init, Windows: cloudbase-init nel template). Senza
`ip_range` è il template a configurare la rete.

## 12. Profili facoltativi

- **Desktop completo (clone di un template Proxmox, Linux o Windows)**: voce `[[full_desktop]]` nell'inventario.
  L'installer clona il template sulla rete del lab e lo avvia. Se il template manca, quella VM viene saltata e il resto
  dell'installazione procede. L'accesso via browser (gateway RDP/VNC) non è ancora incluso: vedere `docs/TEST-REPORT.md`.
- **Container LXC**: non implementato.

## 13. Sicurezza in breve

- La dashboard è raggiungibile solo dalle sorgenti permesse (in origine solo il nodo, quindi via tunnel SSH).
- Il token amministrativo del backend non esce mai dalla VM. Il browser e gli agenti non lo vedono.
- Un desktop non può aprire connessioni verso altri desktop, verso il backend, verso l'API Docker, verso la VM o verso il lab.
- Segreti, chiavi e inventario reale non stanno nel repository. Le chiavi agente sono salvate solo come hash.
- I comandi usano sempre `/bin/bash -p`: così la shell non prende funzioni né file di avvio dall'ambiente di chi lancia.
  Non sostituirlo con `bash` o `sh`.
- Come root il launcher lavora solo in cartelle che solo root può modificare (per esempio sotto `/root` o `/opt`).
  Una prova con `--simulate` in `/tmp` viene rifiutata con codice 3: è voluto.
- Un file che l'installer non ha scritto non viene mai sovrascritto né cancellato (snippet cloud-init, script di rete,
  `/etc/network/interfaces` modificato da altri). In quel caso l'installer si ferma e dice quale file controllare.
- Limiti noti e prove ancora da fare sul nodo reale: `docs/TEST-REPORT.md`.

## 14. Licenza

GNU AGPL-3.0 (file `LICENSE`), come Screenbox. Chi offre ad altri, in rete, una copia modificata del lab deve offrire
anche il suo codice sorgente. I componenti di terzi mantengono le loro licenze (`NOTICE.md`).
