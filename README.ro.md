# proxmox-agent-lab

[English](README.md) | [Italiano](README.it.md) | **Română** | [Русский](README.ru.md) | [日本語](README.ja.md)

Program de instalare pentru un laborator de desktopuri pentru agenți, pe un nod Proxmox VE dedicat.

O singură comandă, lipită în shell-ul root al nodului, creează o mașină virtuală cu Docker, un runtime de desktop și un panou de control.
Din panou, operatorul creează desktopuri Linux cu browser. Fiecare desktop are o singură cheie de agent.
Un agent cu acea cheie vede și controlează numai desktopul său, prin MCP.

> **Stare: instalat și acceptat pe un nod Proxmox VE 9.3 real (imbricat, 29/11, versiunea 0.1.17), inclusiv
> calculatoarele la cerere și agentul din oaspete cu un șablon Ubuntu 24.04. Șabloanele Windows nu sunt încă testate.**
> Ce este dovedit și ce nu: [docs/TEST-REPORT.md](docs/TEST-REPORT.md).

Ghidul operatorului, în italiană: **[README.it.md](README.it.md)**. Începeți de acolo dacă instalați sau administrați laboratorul.

## Instalare cu o singură comandă

Aveți nevoie de:

- un nod Proxmox VE folosit numai pentru laborator, versiunea 8.1 sau mai nouă (și 9.x), cu acces la shell-ul root;
- nimic de la GitHub: depozitul este public, deci nu trebuie token (unul opțional ajută peste 60 de descărcări pe oră);
- acces la Internet pentru noua mașină virtuală (pachete și imagini).

<!-- BEGIN GENERATED COMMANDS -->
Versiunea **0.1.21**, commit `d0af96b5e0a9d71acfde044d084ce8f38a31145a`

SHA-256 pentru `bootstrap.sh`: `0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f`

Lipiți comanda în shell-ul root al nodului. Ea descarcă lansatorul din acest depozit public (fără token),
îi verifică amprenta și pornește întrebările ghidate. Nimic nu este creat înainte să aprobați planul.

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=d0af96b5e0a9d71acfde044d084ce8f38a31145a' && echo '0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a
```
<!-- END GENERATED COMMANDS -->

Ce face comanda:

1. Descarcă `bootstrap.sh` la commitul fixat și îi verifică SHA-256. Dacă amprenta este greșită, nu rulează nimic.
2. Dacă există `/root/.config/pal/github.curlrc` (tokenul opțional numai pentru citire, creat cu comanda "Credenziale" din
   ghidul italian), ambele descărcări îl folosesc. Un token nu este niciodată argument de comandă.
3. Lansatorul descarcă pachetul versiunii, îi verifică amprenta și pornește programul de instalare.
4. Programul întreabă "folosiți setările implicite?". Valorile implicite vin de la nod: primul VMID liber, stocarea cu cel mai mult spațiu, rețeaua laboratorului.
5. Arată planul. Până aici nu există nicio mașină virtuală, iar rețeaua nodului este neschimbată.
6. După confirmare, creează mașina virtuală și serviciile, așteaptă până când fiecare serviciu este gata și afișează cum se deschide panoul.

O rulare fără întrebări, cu un fișier de inventar, este în ghid (capitolul 10). Fișierul exemplu este [inventory.example.toml](inventory.example.toml).

## Ce primiți

| Element | Ce este | Unde rulează |
|---|---|---|
| VM de aplicație | Debian 13 cu Docker, backendul de desktopuri, consola laboratorului și punctul de acces al agenților | pe nodul Proxmox |
| Desktop | un desktop Linux cu browser, într-un container Docker. Nu este o mașină virtuală Proxmox | în VM-ul de aplicație |
| Consola laboratorului | autentificare, "Calculator nou", o cheie de agent pentru fiecare desktop sau calculator, pornire, oprire, resetare, export, ștergere | în VM-ul de aplicație, singurul port publicat |
| Calculator la cerere (opțional) | o mașină virtuală Proxmox reală, clonată dintr-un șablon pregătit de dumneavoastră: Linux, Windows, Android sau macOS | pe nodul Proxmox, în grupul propriu al laboratorului |

Runtime-ul de desktop este [Screenbox](https://github.com/dklymentiev/screenbox) 0.16.1 la un commit fixat, cu cinci corecturi mici (`guest/patches/`).
Consola laboratorului este codul acestui proiect. Ea stă în fața lui Screenbox și este singura cale de intrare.

**Calculatoare la cerere.** Cu `[computers]` în inventar, butonul **Calculator nou** oferă și mașini virtuale Proxmox.
Un controler mic de pe nod le creează cu un token Proxmox care poate acționa numai în grupul laboratorului. Vedeți
ecranul mașinii în browser (noVNC), iar cheia ei de agent dă unui agent AI captură de ecran, maus și tastatură numai pentru acea mașină.
Șabloanele și licențele lor sunt ale dumneavoastră; iOS nu este posibil pe acest hardware. Proiectare: [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md).
Stare: trecut pe un nod Proxmox VE 9.3 real cu un șablon Ubuntu 24.04 (29/11). Placa de rețea a șablonului
trebuie să fie pe bridge-ul laboratorului: altfel Proxmox nu lasă controlerul să îl cloneze.

**Workspace și chat cu agentul.** Pagina **Workspace** arată lista calculatoarelor, ecranul în direct al unuia dintre ele și un chat.
Scrieți o sarcină; un model Claude (API-ul Anthropic, cu cheia dumneavoastră) privește ecranul și folosește mausul și tastatura
acelui calculator în timp ce urmăriți. Îl puteți opri în orice moment. Chatul funcționează pe calculatoarele VM Proxmox, nu pe desktopurile din containere.
Capturile de ecran și textul chatului părăsesc laboratorul către API-ul Anthropic; cheia rămâne în VM-ul de aplicație și niciun browser nu o primește.
Stare: testat cu simulări față de un API de model fals; pagina a rulat pe nodul real; încă nicio rulare cu un model real.
**Redimensionare.** **Ridimensiona** schimbă CPU, RAM și discul unui calculator. Un calculator Linux se schimbă în timp ce rulează, fără repornire
(verificat pe nodul real cu Ubuntu 24.04); celelalte sisteme primesc CPU și RAM la următoarea oprire și pornire. Un disc poate doar să crească.

## Agenți, scripturi și CLI

Ca Orgo, laboratorul poate fi condus de agenți AI și de scripturi, nu numai din panou:

- **Chei de flotă** (panou, secțiunea "Chiavi API"): o cheie creează calculatoare în limita cotei laboratorului și folosește numai
  calculatoarele pe care le-a creat. Revocarea este imediată.
- **MCP de flotă** la `/fleet/mcp` (`computer_types`, `computers_list`, `computer_create`, `computer_use`, ...), același lucru
  ca **API REST** la `/fleet/v1`, și **CLI-ul `pal-lab`** (un singur fișier Python, servit de consolă).
- **Utilizarea calculatorului**: unelte de ecran pe fiecare calculator (captură într-un cadru 1280x800, clic, text, taste, ...), plus
  `desktop` (Vercel [agent-desktop](https://github.com/vercel-labs/agent-desktop): arborele de accesibilitate al aplicațiilor)
  și `shell` când șablonul mașinii are agentul de oaspete al laboratorului (`guest-tools/`).

Proiectare: [docs/PLAN-AGENT-API.md](docs/PLAN-AGENT-API.md). Testat cu simulări; agentul de oaspete pentru Windows a rulat și
agent-desktop real pe un PC cu Windows. Trecut într-o mașină Ubuntu reală pe un nod real; încă nu într-o mașină Windows.

## Comenzile lansatorului

| Comandă | Ce face |
|---|---|
| (niciuna) | mod ghidat: câteva întrebări, planul, apoi instalarea |
| `plan` | arată ce s-ar face. Nu schimbă nimic |
| `install --plan-id <id> --yes` | execută exact planul care a fost arătat |
| `status` | starea mașinilor virtuale și a serviciilor. Codul de ieșire 0 înseamnă sănătos |
| `diagnose` | raport numai în citire, pentru suport |
| `credentials` | cum vă autentificați prima dată (`--reset` dacă parola este pierdută) |
| `acceptance` | test cap la cap: control de către agent, vedere umană, persistență, izolare, resetare |
| `rollback --mode last\|disposable\|purge` | mai întâi previzualizare, apoi aplicare cu identificatorul acelei previzualizări |
| `--simulate <dir>` | repetiție pe un nod simulat. Nu atinge Proxmox |

Coduri de ieșire: `0` în regulă, `2` date greșite, `3` permisiune sau credențial, `4` nod neacceptat, `5` blocat înainte de orice schimbare,
`6` crearea a eșuat, `7` serviciile nu sunt gata, `8` verificarea integrității a eșuat, `9` o altă instalare este în curs,
`10` rollback incomplet.

## Regulile de siguranță ale programului de instalare

- Schimbă numai ce a arătat planul. Un VMID, un bridge sau un fișier al altcuiva nu este atins niciodată.
- După un eșec, rulați din nou aceeași comandă. Ea continuă, refolosește ce este sănătos și repară restul.
- Rețeaua de administrare a nodului nu este folosită niciodată pentru oaspeți. Bridge-ul laboratorului este izolat, numai cu NAT spre exterior.
- Fiecare descărcare este fixată și verificată: lansator, pachet, imagine cloud, sursa upstream, pachete Python.
- Un credențial nu este trimis niciodată către o altă gazdă: lansatorul nu urmează nicio redirecționare.
- O rulare reală nu trece niciodată singură la simulare. Simularea cere opțiunea explicită `--simulate`.
- O cheie de agent deschide un singur desktop. Consola refuză orice apel de unealtă care numește alt desktop.
- Un desktop este construit astfel încât să nu poată deschide conexiuni către alte desktopuri, către backend, către API-ul Docker sau către
  rețeaua laboratorului. Testul de acceptare verifică acest lucru din interiorul unui desktop: a trecut pe Docker real (CI) și pe nodul real.

## Starea dovezilor

Raportul de test folosește aceste cuvinte și nu altele:

| Stare | Înțeles | Astăzi |
|---|---|---|
| PASS (fixture) | codul real al proiectului față de nodul simulat sau de backendul fals | motorul de instalare, modul ghidat, consola laboratorului |
| PASS (real services) | rulat față de un serviciu extern real | calea de descărcare față de API-ul GitHub, cu și fără token; rulările CI |
| PASS (live PVE) | rulat pe un nod Proxmox real | instalare, acceptare, panou, repornire, actualizări, calculatoare la cerere, agent de oaspete, chei API (Proxmox VE 9.3 imbricat) |
| PENDING | scris, niciodată executat | șabloane Windows, Android și macOS pe un nod real |

Un judecător extern, de la alt furnizor, a revizuit patru versiuni. A găsit defecte de fiecare dată.
Înregistrările sunt în `docs/GAUNTLET-ROUND-1.md` până la [docs/GAUNTLET-ROUND-4.md](docs/GAUNTLET-ROUND-4.md).
Considerați codul revizuit, nu dovedit.

## Structura depozitului

| Cale | Conținut |
|---|---|
| `bootstrap.sh` | lansatorul. Doar verifică, descarcă, validează și pornește |
| `pal/` | motorul de instalare. Numai biblioteca standard Python: plan, instalare, stare, diagnostic, rollback, mod ghidat, simulator |
| `pal/controller/` | controlerul de pe nod pentru calculatoarele la cerere (instalat și pornit de programul de instalare când este activat) |
| `guest/` | ce rulează în VM-ul de aplicație: configurare, firewall, fișier Compose, unități systemd, consola laboratorului (`guest/gateway`) |
| `lock/` | revizii upstream fixate și amprente |
| `release/` | construiește pachetul determinist și scrie comenzile operatorului în ghiduri |
| `releases/` | pachetul și înregistrarea versiunii curente |
| `tests/` | teste cu simulări, backendul fals, testul de descărcare față de GitHub |
| `guest-tools/` | agentul de oaspete și programele lui de instalare pentru șabloane de calculator Windows și Linux |
| `docs/` | decizii, raport de test, listă de verificare pe nodul real, înregistrări de revizuire, dovezi |

## Dezvoltare

```bash
python -W error::ResourceWarning -m unittest tests.test_engine tests.test_guided tests.test_gateway tests.test_computers \
  tests.test_controller tests.test_controller_guest tests.test_rfb tests.test_computers_console tests.test_computers_chain \
  tests.test_guest_channel tests.test_fleet tests.test_gateway_image tests.test_nofollow tests.test_docs tests.test_chat tests.test_resize
shellcheck -x -S style bootstrap.sh guest/*.sh guest-tools/linux/*.sh tests/test_distribution.sh
TOKEN_FILE=<file with a read token> bash tests/test_distribution.sh
```

Testele consolei au nevoie de pachetele din `guest/gateway/requirements.lock`. ShellCheck este 0.11.0.
CI (`.github/workflows/ci.yml`) rulează la fiecare push pe `main` și la pull requesturi: toate suitele și lint, lansatorul
ca root pe Linux, și serviciile reale pe Docker cu testul de acceptare și o rulare în browser.

O versiune are doi pași: `python release/release.py build`, commit și push, apoi `python release/release.py commands --ref <commit>`.
Al doilea pas scrie commitul și amprentele în fișierul englez, în traducerile lui, în ghidul italian și în lista de verificare.
Nu modificați manual acele blocuri. `tests.test_docs` verifică faptul că fiecare traducere păstrează structura fișierului englez.

## Documente

- [README.it.md](README.it.md): ghidul operatorului (italiană)
- [README.md](README.md), [README.ru.md](README.ru.md), [README.ja.md](README.ja.md): această pagină în engleză, rusă și japoneză
- [docs/LIVE-CHECKLIST.it.md](docs/LIVE-CHECKLIST.it.md): lista de verificare pentru prima rulare pe nodul real (italiană)
- [docs/TEST-REPORT.md](docs/TEST-REPORT.md): ce este dovedit, la ce nivel, și ce rămâne de făcut
- [docs/DECISIONS.md](docs/DECISIONS.md): decizii de proiectare și golurile de izolare găsite în runtime-ul upstream
- [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md): calculatoare la cerere, contractul dintre programul de instalare, controler și consolă
- [NOTICE.md](NOTICE.md): componente terțe și licențe

## Licență

[GNU AGPL-3.0](LICENSE). Se potrivește cu Screenbox, pe care laboratorul îl instalează și îl corectează (`guest/patches/`): dacă rulați
o copie modificată pentru alte persoane printr-o rețea, trebuie să le oferiți sursa ei. Componentele terțe își păstrează
licențele ([NOTICE.md](NOTICE.md)).
Screenbox este AGPL-3.0: vedeți [NOTICE.md](NOTICE.md) pentru cum este folosit și pentru cele cinci corecturi pe care le aplică programul de instalare.
