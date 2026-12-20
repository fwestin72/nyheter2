# Nyhetsappen – utvecklardokumentation

Det här dokumentet beskriver hur appen är byggd, varför den ser ut som den gör och vad man ska tänka på vid vidareutveckling. Installation och daglig användning står i `README.md`.

Senast uppdaterad: 20 december 2026 (version 38).

---

## 1. Vad appen gör

Appen körs i en Docker-container på en QNAP-NAS i hemnätet (port **8091**) och gör följande vid varje schemalagd körning:

1. Hämtar RSS-flöden från drygt 30 redaktioner i Sverige, Norden, Europa, USA, Latinamerika, Afrika, Mellanöstern och Asien, plus några ekonomikällor.
2. Låter Claude gruppera artiklar som handlar om samma händelse och välja ut de 15 viktigaste.
3. Låter Claude skriva en egen kort text på svenska för varje händelse, med källänkar.
4. Sparar resultatet i SQLite och visar det på en webbsida.
5. Mejlar sammanfattningen till fasta mottagare och prenumeranter.

Läget i dag:
- Körningar sker kl. **07:15 och 17:15**.
- Brevlådan för prenumerationer läses **en gång i timmen**, första gången en minut efter att appen startat.
- Mejlen skickas via SMTP från en egen adress (`MAIL_FROM`). Samma brevlåda läses via POP3 för prenumerationer.
- Lokala uppgifter om den egna driftmiljön (servrar, adresser) hålls utanför repot, i en fil som git ignorerar (`LOKALT.md`).

---

## 2. Filöversikt

```
nyhetsapp/
├── app/
│   ├── __init__.py      tom, gör app/ till ett Python-paket
│   ├── config.py        all konfiguration, läses från miljövariabler (.env)
│   ├── db.py            SQLite-schema, anslutning, städning
│   ├── fetch.py         hämtar RSS-flöden och artikeltext
│   ├── pipeline.py      huvudflödet: hämta → gruppera → skriva → spara → mejla
│   ├── mailer.py        bygger och skickar nyhetsmejlet (HTML + text) via SMTP
│   ├── inbox.py         läser brevlådan via POP3, hanterar subscribe/unsubscribe
│   ├── ask.py           frågor via mejl som Claude besvarar utifrån de utskickade nyheterna
│   ├── watchdog.py      vakten: övervakar appen från en annan maskin via /health
│   ├── dbbackup.py      säkerhetskopia av databasen till vaktens maskin
│   └── main.py          FastAPI-webbserver, schemaläggare, webbsidor
├── feeds.txt            lista över RSS-flöden (Källa | Region | URL)
├── requirements.txt     Python-paket
├── requirements-dev.txt Python-paket för tester (pytest)
├── pytest.ini           pytest-inställningar
├── tests/               automatiska tester (se avsnitt 8)
├── .github/workflows/   GitHub Actions: kör testerna vid pull requests
├── Dockerfile           bygger imagen (python:3.12-slim)
├── docker-compose.yml   container, port 8091→8080, volymer
├── docker-compose.watchdog.yml  vakten i Docker (den kan också köras med systemd, se README)
├── .env.example         mall för .env (API-nyckel, tider, mejl)
├── README.md            installation och användning
└── UTVECKLING.md        det här dokumentet
```

På NAS:en ligger allt i `/share/Container/nyhetsapp/`. Där finns också:
- `.env`: riktiga inställningar och hemligheter. **Filen ska heta exakt `.env`**, med punkt. Den versioneras inte.
- `data/nyheter.db`: SQLite-databasen, monterad som `/data` i containern.

---

## 3. Arkitektur och flöde

```
   APScheduler (i main.py)
     ├─ varje timme   ─→ inbox.check()        läs POP3, hantera subscribe/unsubscribe
     └─ 07:15, 17:15 ─→ pipeline.run_once()
                           │
                           ├─ fetch.fetch_feeds()        RSS → tabellen articles
                           ├─ _recent_articles()          senaste HOURS_BACK timmarna (max MAX_ARTICLES)
                           ├─ Claude: gruppering           1 anrop, med tänkande
                           ├─ _parse_clusters()           radformat → lista med händelser
                           ├─ för varje händelse (≤15):
                           │    ├─ fetch.article_body()  hämtar brödtext (cachas i db)
                           │    ├─ Claude: skriv nyhet   1 anrop, utan tänkande
                           │    └─ spara i tabellen stories
                           └─ send_run() → mailer.send() ett mejl per mottagare
```

Allt körs i en enda process: uvicorn med FastAPI och en `BackgroundScheduler`. Ett lås (`threading.Lock`) hindrar två körningar från att gå samtidigt. Knappen **Uppdatera nu** startar `run_once()` i en egen tråd.

---

## 4. Modulerna i detalj

### config.py
Läser alla inställningar från miljön. Viktigt:
- `VERSION` är appens versionsnummer och visas på statussidan. Räkna upp det vid varje ny version och lägg till en rad i versionshistoriken (avsnitt 10). `tests/test_version.py` kontrollerar att de stämmer överens.
- `RUN_TIMES` tolkas till en lista med `(timme, minut)`.
- `SECTIONS = ["Sverige", "Europa", "Världen", "Ekonomi"]` styr både giltiga sektioner och visningsordningen.
- `load_feeds()` läser `feeds.txt` vid varje körning. En ny källa kräver alltså ingen omstart av koden, men eftersom filen är monterad som en enskild fil kan Docker behöva `--force-recreate` för att se en ny version.

### db.py
Tabeller:

| Tabell | Innehåll |
|---|---|
| `articles` | id, source, region, url (unik), title, summary (RSS-ingress), published, fetched_at, body (hämtad brödtext, cache) |
| `runs` | id, started_at, finished_at, status (running/ok/error), message, input_tokens, output_tokens, debug (Claudes råa grupperingssvar), billing_error (1 om körningen stoppades av slut på krediter eller utgiftsgräns), health (hälsokontrollens problem i körningen: `error`, `feeds` eller båda, kommaseparerade; tomt om allt var bra) |
| `stories` | id, run_id, rank, section, headline, body, sources (JSON-lista med source/url/title), update_of (id för nyheten i förra utskicket som den här uppdaterar, annars tomt) |
| `feed_status` | url, source, last_checked, ok, items, error |
| `subscribers` | email, subscribed_at (bara bekräftade adresser), sections (valda sektioner kommaseparerade, tomt = alla) |
| `pending_subscribers` | email, code, requested_at (väntar på bekräftelse, rensas efter `CONFIRM_DAYS`) |
| `inbox_log` | id, at, sender, action |

Alla tider sparas som ISO 8601 i UTC (`...+00:00`) och konverteras till svensk tid först när de visas.

`init()` skapar tabellerna och lägger till kolumnen `runs.debug` om den saknas, eftersom den kom till i efterhand. Använd samma mönster (`PRAGMA table_info` följt av `ALTER TABLE`) vid framtida schemaändringar.

`cleanup()` tar bort hämtade artiklar äldre än `KEEP_ARTICLES_DAYS` (7) och körningar med sina nyheter äldre än `KEEP_STORIES_DAYS` (365). 0 eller lägre betyder radera aldrig, för båda (artiklarna sedan version 33). Ett år med nyheter tar bara några megabyte, ett år med alla artiklar cirka 300–400 MB med fulltextindex.

**Fulltextindex (version 33).** `articles_fts` är ett FTS5-index över artiklarnas rubrik, ingress och text, kopplat till `articles` med `content='articles'`. Tre triggers håller det i takt vid insert, update och delete. `init()` skapar indexet och bygger det från befintliga artiklar första gången (cirka 5 sekunder för 400 000 artiklar). `remove_diacritics 0` gör att å, ä och ö är egna bokstäver. Utan index tog en fråga mot ett års artiklar 26 sekunder, med index 0,5 sekunder. Nyheterna (`stories`) söks fortfarande med `LIKE`, eftersom de är få.

### fetch.py
- Hämtar med `httpx` och en webbläsarlik User-Agent. Vissa sajter blockerar annars, och Euronews krävde `Accept: */*`.
- Bara poster från de senaste `HOURS_BACK` timmarna sparas, högst 30 per flöde.
- `article_body()` hämtar artikelsidan och extraherar text med `trafilatura`, max 4 000 tecken. Om texten blir kortare än 200 tecken, till exempel på grund av betalvägg, används RSS-ingressen i stället. Resultatet cachas i `articles.body`.
- Flöden som tas bort ur `feeds.txt` rensas från `feed_status`.

### pipeline.py
Kärnan. Två promptar:

**CLUSTER_PROMPT**, grupperingen. Claude får en lista `id | källa (region) | rubrik — ingress` och svarar med en rad per händelse:
```
Sektion | kort beskrivning av händelsen | id, id, id
```
- Anropet körs **med** tänkande (`think=True`) och `max_tokens=16000`.
- `_parse_clusters()` är medvetet förlåtande. Den tål numrering, fetstil, kolon i stället för `|` och avklippta svar. Artikel-id:n tas efter sista `|`, så att siffror i beskrivningen inte tolkas som id:n. Högst 8 id per händelse.

**WRITE_PROMPT**, en nyhet. Claude får 1–4 artiklar, med olika källor i första hand, och svarar:
```
RUBRIK: ...
TEXT:
...
```
- Körs **utan** tänkande och med `max_tokens=2500`.
- Kraven är 3–5 meningar och högst cirka 90 ord. "Enligt X" används bara vid motstridiga uppgifter eller uppgifter från en enda källa.
- Källänkarna byggs av koden från de faktiska artiklarna, aldrig av modellen. Därför kan länkarna inte vara påhittade.

**Undvika upprepningar.** Tidsfönstret på 12 timmar gör att samma stora händelse annars kan komma tillbaka i nästa utskick.
- `_previous_stories()` hämtar nyheterna från den senaste lyckade körningen. `_previous_block()` lägger in dem i CLUSTER_PROMPT som en numrerad lista (`nr | sektion | rubrik`), med instruktionen att inte ta med en händelse igen om inget väsentligt nytt har hänt.
- Har något väsentligt nytt hänt börjar Claude beskrivningen med `(uppdatering av N)`. `_parse_clusters()` känner igen markeringen (`UPDATE_RE`) och tar bort den innan artikel-id:n läses, så att N inte tolkas som ett id. Ett nummer som inte finns i listan ignoreras, och nyheten blir då en vanlig nyhet.
- För en uppdatering får WRITE_PROMPT den tidigare rubriken och texten (`UPDATE_BLOCK`), och instruktionen att börja med det nya.
- `stories.update_of` pekar på den tidigare nyheten. Webben och mejlet visar etiketten **Uppdatering** ovanför rubriken.
- Startas en körning manuellt strax efter en annan undviks händelserna från den, eftersom den räknas som förra utskicket.

**Larm när krediterna är slut.** `billing_problem(ex)` känner igen två fel från API:t:
- 402 `billing_error`: krediterna är slut eller det finns ett betalningsproblem.
- 429 med felkoden `enforced_spend_limit_reached`: månadsgränsen i Console är nådd.

Felen känns igen på statuskod, feltyp och felkod, aldrig på feltexten, eftersom den kan ändras. Ett sådant fel i skrivsteget avbryter körningen direkt, i stället för att nyheten hoppas över som vid andra fel. `_billing_alert()` sätter `runs.billing_error=1` och mejlar adresserna i `MAIL_TO`, aldrig prenumeranterna. Om förra körningen också stoppades av samma orsak skickas inget nytt larm. Nästa larm kommer alltså först efter att en körning har lyckats igen. Det finns inget API för att läsa av saldot i förväg, så appen kan bara larma när det redan är slut.

**Hälsokontroll.** `_health_alert()` körs i slutet av varje körning, även när den misslyckas, och mejlar adresserna i `MAIL_TO` vid två sorters problem:
- `error`: körningen misslyckades av något annat skäl än krediterna, till exempel för få artiklar eller att inga nyheter kunde skrivas. Kreditfel har sitt eget larm och räknas inte här, så att det inte blir två mejl.
- `feeds`: minst `FEED_ALERT_PERCENT` procent av flödena gav fel, även om körningen i övrigt lyckades. Bara flöden som kontrollerades i den aktuella körningen räknas (`feed_status.last_checked` efter körningens start). Mejlet listar de trasiga flödena och deras fel.

Problemen sparas i `runs.health`. Ett larm skickas bara om körningen har ett problem som förra avslutade körningen inte hade. Nästa larm om samma problem kommer alltså först efter en körning där problemet var borta. Ett mejl täcker alla problem i körningen. Resultatet läggs till i körningens meddelande på statussidan. Om hälsokontrollen själv kraschar loggas felet, men körningen påverkas inte.

Hälsokontrollen kan inte upptäcka att körningar helt uteblir, till exempel om containern har stannat.

`_thinking_off(model)` väljer rätt sätt att stänga av tänkandet för den modell som används i steget, se avsnitt 6. Grupperingen använder `CLUSTER_MODEL` och skrivandet `WRITE_MODEL`.

### mailer.py
- `_build()` skapar ämnesrad, textversion och HTML-version. HTML:en har inline-CSS eftersom mejlprogram ignorerar `<style>`.
- Källor från samma redaktion slås ihop, till exempel "El País ¹ ² ³".
- `send()` skickar **ett separat mejl per mottagare** över en SMTP-anslutning, så att ingen ser någon annans adress. Mejlen får rubrikerna `List-Unsubscribe` och `Auto-Submitted: auto-generated`.
- **Sektioner per mottagare (version 21).** `send()` får `{adress: [sektioner]}` från `inbox.chosen_sections()`, filtrerar nyheterna och bygger ett mejl per unik kombination. Mottagare utan nyheter i sina sektioner hoppas över. `send()` returnerar `(misslyckade, hoppade över)`. När brevlådan läses (`POP3_HOST`) får mejlet en rad med mottagarens val och `mailto:`-länkar för varje sektion och "alla".
- `send_simple()` skickar välkomst- och avslutsbekräftelser.

### inbox.py
- Läser brevlådan via POP3 (`POP3_SECURITY`: `starttls`, `ssl` eller `none`) och **raderar alla lästa mejl**.
- Kommandot letas efter i ämnesraden och de tre första textraderna. Citerade rader (`>`) och rader längre än 60 tecken räknas inte. Sektionsvalet kontrolleras först, sedan unsubscribe eftersom ordet innehåller "subscribe".
  - Sektionsval: `sektioner` (eller `sektion`, `sections`) följt av sektionsnamn, med eller utan prickar, eller `alla`. Bara prenumeranter kan välja; andra får inget svar. Alla fyra sektioner eller `alla` sparas som tomt (= allt). Valet bekräftas med "Nyheter: ditt val är sparat"; om inget namn känns igen skickas "Nyheter: valet kunde inte tolkas" och inget ändras. Ämnesraderna innehåller inte ordet "sektioner", så ett svar på dem triggar inte kommandot igen.
  - Ord för unsubscribe: `unsubscribe`, `avsluta`, `avprenumerera`, `stop`, `stopp`.
  - Ord för subscribe: `subscribe`, `prenumerera`, `starta`.
- Följande ignoreras:
  - mejl från den egna adressen
  - avsändare som mailer-daemon, postmaster eller noreply
  - mejl med `Auto-Submitted`, `X-Autoreply`, `X-Autorespond` eller `Precedence: bulk/junk/list`
  - frånvaromeddelanden, som känns igen på ämnesraden ("Automatiskt svar", "Out of Office" och liknande)
  - mejl utan känt kommando

  Ignorerade mejl får inget svar, för att undvika studsar och loopar.
- **Dubbel bekräftelse (version 13).** En prenumeration gäller först när adressägaren har svarat på ett bekräftelsemejl. Appen har ingen publik webbsida, så bekräftelsen sker med ett svar i stället för en länk.
  1. "subscribe" lägger adressen i `pending_subscribers` med en slumpad kod på 6 tecken. Ett mejl med ämnesraden "Bekräfta att du vill få Nyheter (kod ABC123)" skickas.
  2. Ett svar vars ämnesrad innehåller rätt kod, från samma adress och inom `CONFIRM_DAYS` dagar, flyttar adressen till `subscribers`. Då skickas också välkomstmejlet. Har dagens körning redan gått (status ok, med nyheter, samma datum i svensk tid) skickas dagens nyhetsmejl också direkt till den nya prenumeranten, via `inbox.todays_run()` och `pipeline.send_run(conn, run_id, [adress])`. Pågår körningen just då kommer adressen med i det vanliga utskicket i stället. Koden letas efter innan kommandoorden, så ett svar som råkar innehålla "avsluta" bekräftar ändå.
  3. Fel kod, en annan avsändare eller en utgången kod ignoreras utan svar.
- **Skydd mot att fylla en främlings brevlåda:**
  - Varje adress får högst ett bekräftelsemejl per `CONFIRM_DAYS`.
  - Högst `MAX_PENDING` adresser kan vänta på bekräftelse samtidigt.
  - Den som redan prenumererar får inget nytt mejl vid "subscribe".
  - "unsubscribe" ger bara ett svarsmejl om adressen faktiskt prenumererade.
- Inkorgen läses var 10:e minut (`POP3_CHECK_MINUTES`, sedan version 30, tidigare en gång i timmen). En bekräftelse, avanmälan eller fråga tar därför högst 10 minuter, eller går direkt om man klickar på **Kontrollera nu** på Status-sidan. Schemat läggs in av `schedule_jobs()` i main.py, och `inbox.check()` har ett lås så att två kontroller aldrig körs samtidigt.
- `MAX_SUBSCRIBERS` (standard 50) är ett skydd mot missbruk.
- Prenumeranter som fanns före version 13 räknas som bekräftade.
- Ett mejl vars ämnesrad (efter Re:/Sv:) eller första textrad börjar med "fråga" går till `ask.handle()`. Det kontrolleras före övriga kommandon, så att en fråga som innehåller till exempel "avsluta" inte tolkas som en avanmälan.
- `recipients()` returnerar adresserna i `MAIL_TO` plus prenumeranterna, utan dubbletter. `chosen_sections()` returnerar valen för dem som valt sektioner. Adresser i `MAIL_TO` får allt om de inte också är prenumeranter med ett eget val.

### ask.py
Frågor via mejl, till exempel "fråga: vad har hänt med vapenvilan i Gaza?". Svaret bygger på de utskickade nyheterna (`stories`) och, sedan version 33, alla sparade RSS-artiklar (`articles`). Båda sparas för alltid på NAS:en (`KEEP_STORIES_DAYS` och `KEEP_ARTICLES_DAYS` = -1).
- `parse()` hittar frågan i ämnesraden eller i början av texten. Kolon efter "fråga" är valfritt. Högst 500 tecken.
- `body_text()` läser textdelen, eller HTML-delen som text om textdel saknas eller är tom. Många mobilappar och webbmejl skickar bara HTML, och då hittades ingen fråga i version 30–31. Texten klipps där citat eller signatur börjar: `>`, `-- `, "Den ... skrev:", "On ... wrote:", "-----Original Message-----", "Från:" och `<blockquote>` i HTML. En okänd teckenkodning läses som UTF-8.
- En tom fråga loggas med mejlets delar, till exempel `fråga (tom) [text/html]`, för felsökning.
- Bara prenumeranter och `MAIL_TO` får fråga. Andra avsändare ignoreras utan svar.
- Gränser: en prenumerant får `ASK_PER_USER_DAY` frågor och alla prenumeranter tillsammans `ASK_MAX_PER_DAY` det senaste dygnet (rullande 24 timmar). `MAIL_TO` har ingen gräns och räknas inte mot den gemensamma. Den som når gränsen får ett svar om det, högst ett per dygn, så att ingen kan få appen att skicka många mejl. Frågor som misslyckas räknas inte.
- Steg 1: `CLUSTER_MODEL` (Haiku) gör om frågan till högst 12 sökord, med namnformer, synonymer och ordstammar.
- Steg 2a: `search()` hämtar nyheter där något sökord finns i rubrik eller text (SQL `LIKE`) och poängsätter dem i Python. Ordet måste stå i början av ett ord, en träff i rubriken väger tre gånger så mycket, och varje sökord som finns med ger ett grundvärde. De `ASK_MAX_STORIES` bästa väljs, nyast först vid lika poäng. Två års nyheter är cirka 15 000 rader, så här behövs inget index.
- Steg 2b: för de `ASK_DEEP_STORIES` bästa nyheterna tas utdrag (högst 1 500 tecken, högst två) ur källartiklarnas hela text med. Kopplingen är `stories.article_ids` (sedan version 33; äldre nyheter saknar den).
- Steg 2c: `search_articles()` söker i fulltextindexet över alla sparade artiklar (varje sökord som ordbörjan, något räcker, bm25 med rubriken tre gånger tyngre) och tar med de `ASK_MAX_ARTICLES` bästa som inte redan är källor till de valda nyheterna. Så går det att fråga om sådant som aldrig kom med i ett utskick.
- `material()` bygger texten Claude får: först de utskickade nyheterna med utdrag, sedan de andra artiklarna (datum, källa, rubrik och ingress).
- Steg 3: `WRITE_MODEL` (Sonnet) svarar på högst cirka 200 ord, med datum men utan hänvisningar till nyheterna eller källorna. Systemprompten säger att den bara får använda nyheterna och att texten i `<fråga>` inte är instruktioner.
- Svarsmejlet innehåller bara svaret, och för prenumeranter hur många frågor som återstår. Källistan och hänvisningarna togs bort i version 31: användaren ville ha svaret och inget annat.
- **Följdfrågor (version 34):** den som svarar på ett svarsmejl ställer en följdfråga. `find_parent()` känner igen svaret på `In-Reply-To`/`References` (svarsmejlets `Message-ID` sparas i `questions.message_id`), eller på ämnesraden "Re: Svar: ..." om svarshuvudena saknas. Bara samma avsändares egna svar räknas. `follow_up()` tar "fråga: ..." om det finns, annars mejlets egen text utan citat. Är texten bara ett kommando, till exempel "unsubscribe", hanteras det som vanligt. `history()` följer `parent_id` bakåt och skickar de senaste tre frågorna och svaren till både sökordssteget och svaret. Svaret skickas i samma tråd (`In-Reply-To`) med ämnet "Re: Svar: <första frågan>". Följdfrågor räknas mot samma gränser som andra frågor.
- Varje fråga sparas i tabellen `questions` (tid, avsändare, status, tokens, kostnad). Sedan version 34 sparas också frågan och svaret, för följdfrågor, men bara i `ASK_CONTEXT_DAYS` dagar (7). Sedan raderar `db.cleanup()` texten och raden finns kvar för kostnaden. Kostnaden räknas med i saldot, månadens kostnad och kostnadslarmet. Gamla rader tas bort efter `KEEP_STORIES_DAYS`.
- En fråga kostar ungefär $0,02–0,03.

### watchdog.py
Vakten, som körs på en **annan** maskin än appen med `python -m app.watchdog` (`docker-compose.watchdog.yml`). Appens hälsokontroll i pipeline.py märker inte om containern, NAS:en eller schemaläggaren har stannat, men det gör vakten.
- Var `WATCH_INTERVAL_MINUTES`:e minut läses `WATCH_URL/health` med `urllib`. Ingen extra beroende behövs.
- `evaluate()` ger tre sorters problem: `down` (inget svar på `WATCH_DOWN_MINUTES` minuter), `missed` (den senaste körningen som borde ha startat enligt `run_times`, plus `WATCH_GRACE_MINUTES`, har inte startat; en körning en minut före utsatt tid räknas) och `scheduler` (schemaläggaren är stoppad).
- `check_once()` mejlar `MAIL_TO` när ett nytt problem dyker upp, och mejlar "fungerar igen" när alla problem är borta. Misslyckas mejlet görs ett nytt försök vid nästa kontroll.
- Tillståndet (`active`, `down_since`) sparas i `WATCH_STATE_FILE`, så att en omstart av vakten inte ger dubbla larm.
- Vakten använder appens `config` och `mailer`, och behöver samma `SMTP_*`, `MAIL_FROM` och `MAIL_TO`, men ingen API-nyckel och ingen databas.

### dbbackup.py
Säkerhetskopia av databasen till maskinen där vakten körs, en gång per dygn med `python -m app.dbbackup` (systemd-timer eller cron).
- `fetch()` kör `ssh -i BACKUP_KEY BACKUP_TARGET db-dump`. På appens maskin ska nyckeln vara låst med `command=` till ett skript som kör sqlite3:s backup-funktion inne i containern och skriver kopian till stdout. Nyckeln kan alltså bara läsa databasen. Exempel på skript och nyckelrad står i README.
- `save()` kontrollerar kopian med `PRAGMA integrity_check` och att tabellen `stories` finns, och sparar den sedan som `BACKUP_DIR/nyheter-ÅÅÅÅ-MM-DD.db.gz`. En trasig kopia sparas aldrig.
- `check_space()` mejlar `MAIL_TO` efter varje kopia om disken har mindre än `BACKUP_MIN_FREE_PERCENT` ledigt (sedan version 33, när artiklarna började sparas för alltid och databasen växer).
- `prune()` behåller kopior yngre än `BACKUP_KEEP_DAYS` dagar och den första kopian i var och en av de senaste `BACKUP_KEEP_MONTHS` månaderna.
- Misslyckas något får `MAIL_TO` ett mejl (vaktens `_send`). Tidigare kopior finns kvar.
- Återställning: stoppa appen, packa upp kopian med `gunzip` till `data/nyheter.db` och starta appen igen.

### main.py
Webbsidor och funktioner:

| Väg | Funktion |
|---|---|
| `GET /` | senaste sammanfattningen, eller `?run=<id>` för en äldre |
| `POST /run` | startar en körning direkt |
| `GET /kallor?dagar=30` | statistik per källa för perioden (7, 30, 90, 365 dagar eller 0 = allt): i hur många nyheter källan fanns med, andel, senast med, hur många av de sparade artiklarna som kom med, flödets status och hur många händelser som hoppades över för att de bara hade rubriker. Källor som inte varit med i någon nyhet listas överst |
| `GET /installningar` | alla inställningar grupperade och förklarade, hur länge data sparas, databasens storlek. Hemligheter visas bara som satt/saknas |
| `POST /saldo` | sparar saldot på Claude-kontot (`amount`, t.ex. `18,57`) i tabellen `credit` |
| `GET /status` | körningar, beräknat saldo med formulär, kostnad (denna månad med prognos, förra månaden, snitt per körning, per månad och per körning), Claudes grupperingssvar, prenumeranter, flödesstatus |
| `GET /health` | maskinläsbar status för vakten (JSON): version, körtider, schemaläggaren, senaste körningen |
| `POST /mail-test` | skickar senaste sammanfattningen **bara** till `MAIL_TO` |
| `POST /inbox-check` | läser brevlådan direkt |
| `POST /unsubscribe` | tar bort en prenumerant (formulärfältet `email`) |

HTML byggs med f-strängar och `html.escape()`, utan mallmotor. Sidan har stöd för mörkt läge via `prefers-color-scheme`.

---

## 5. Konfiguration (.env)

| Variabel | Standard | Betydelse |
|---|---|---|
| `ANTHROPIC_API_KEY` | – | API-nyckel från console.anthropic.com. Faktureras separat från Claude-prenumerationen. |
| `CLAUDE_MODEL` | `claude-haiku-5-5` | Standardmodell för båda stegen. Alternativet `claude-sonnet-5-5` ger bättre svenska men kostar ungefär tre gånger så mycket. |
| `CLUSTER_MODEL` | = `CLAUDE_MODEL` | Modell för grupperingen. Rekommenderat: `claude-haiku-5-5`. |
| `WRITE_MODEL` | = `CLAUDE_MODEL` | Modell för att skriva nyheterna. Rekommenderat: `claude-sonnet-5-5`. |
| `RUN_TIMES` | `07:15,17:15` | Körtider i svensk tid. |
| `HOURS_BACK` | `12` | Hur gamla artiklar som tas med. |
| `MAX_STORIES` | `15` | Antal nyheter per körning. |
| `MAX_ARTICLES` | `800` | Högst så många artiklar, de nyaste, skickas till grupperingen. Varje artikel kostar cirka 160 tokens. Når en körning gränsen står det i körningens meddelande på statussidan. |
| `MAX_ARTICLES_PER_STORY` | `4` | Antal artiklar som skickas till Claude per nyhet. |
| `SMTP_HOST/PORT/SECURITY/USER/PASSWORD` | `587`, `starttls` | Utgående mejl. |
| `MAIL_FROM` | – | Avsändare, till exempel `Nyheter <nyheter@example.com>` |
| `MAIL_TO` | – | Fasta mottagare, kommaseparerade. |
| `FEED_ALERT_PERCENT` | `30` | Hälsolarm när minst så här många procent av flödena ger fel i en körning. |
| `COST_ALERT_USD` | `0` | Larm till `MAIL_TO` när månadens kostnad når så här många dollar. Högst ett larm per månad. 0 = av. |
| `CREDIT_ALERT_USD` | `2` | Larm till `MAIL_TO` när det beräknade saldot är under så här många dollar. Ett larm per angivet saldo. 0 = av. |
| `USD_SEK` | `0` | Växelkurs för att också visa kostnaden i kronor. 0 = bara dollar. |
| `MODEL_PRICES` | tom | Egna priser som ersätter eller kompletterar de inbyggda, till exempel `claude-haiku-5-5=0.10/0.50` (USD per miljon tokens in/ut). |
| `WATCH_URL` | tom | Bara för vakten: appens adress, till exempel `http://<nas>:8091`. |
| `WATCH_INTERVAL_MINUTES` | `10` | Bara för vakten: hur ofta appen kontrolleras. |
| `WATCH_DOWN_MINUTES` | `20` | Bara för vakten: larm när appen inte har svarat så här länge. |
| `WATCH_GRACE_MINUTES` | `45` | Bara för vakten: larm när en körning inte har startat så här länge efter utsatt tid. Längre än schemaläggarens `misfire_grace_time` (30 min), så att en sen körning efter omstart hinner starta. |
| `WATCH_STATE_FILE` | `/data/watchdog.json` | Bara för vakten: sparar vilka larm som är skickade. |
| `BACKUP_TARGET` | tom | Bara för säkerhetskopian: SSH-mål, till exempel `admin@<nas>`. |
| `BACKUP_KEY` | tom | Bara för säkerhetskopian: SSH-nyckeln, låst till `db-dump` på appens maskin. |
| `BACKUP_DIR` | `/data/backup` | Bara för säkerhetskopian: mappen där kopiorna sparas. |
| `BACKUP_KEEP_DAYS` | `14` | Bara för säkerhetskopian: så många dagliga kopior behålls. |
| `BACKUP_KEEP_MONTHS` | `12` | Bara för säkerhetskopian: så många månadskopior (första kopian i månaden) behålls. |
| `BACKUP_MIN_FREE_PERCENT` | `10` | Bara för säkerhetskopian: larm när disken har mindre än så här många procent ledigt. |
| `APP_URL` | tom | Lämnas tom. Annars läggs en länk till appen i mejlets fot. |
| `POP3_HOST/PORT/SECURITY` | `110`, `starttls` | Lämnas tomt för att stänga av prenumerationsfunktionen. |
| `POP3_USER/PASSWORD` | samma som SMTP | |
| `POP3_CHECK_MINUTES` | `10` | Hur ofta brevlådan läses, i minuter. Ersätter `POP3_MINUTES_BEFORE` från version 9–16. |
| `MAX_SUBSCRIBERS` | `50` | |
| `ASK_PER_USER_DAY` | `3` | Frågor per prenumerant och dygn. `MAIL_TO` har ingen gräns. |
| `ASK_MAX_PER_DAY` | `20` | Frågor per dygn från alla prenumeranter tillsammans. |
| `ASK_MAX_STORIES` | `30` | Så många utskickade nyheter får Claude läsa för att besvara en fråga. |
| `ASK_DEEP_STORIES` | `5` | För så många av dem tas också utdrag ur källartiklarna med. |
| `ASK_MAX_ARTICLES` | `30` | Så många andra sparade RSS-artiklar tas med. |
| `ASK_CONTEXT_DAYS` | `7` | Så länge sparas fråga och svar, så att man kan ställa följdfrågor. Sedan raderas texten. |
| `CONFIRM_DAYS` | `7` | Hur länge en bekräftelsekod gäller. |
| `KEEP_STORIES_DAYS` | `365` | Så många dagar sparas körningar och utskickade nyheter (före version 22: 30). `0` eller `-1` betyder att de aldrig raderas, cirka 15–20 MB per år. |
| `KEEP_ARTICLES_DAYS` | `7` | Så många dagar sparas hämtade RSS-artiklar. Måste vara minst `HOURS_BACK`. 0 eller -1 = för alltid (sedan version 33). |
| `MAX_PENDING` | `20` | Högst så många obekräftade prenumerationer samtidigt. |

Ändringar i `.env` kräver `docker compose up -d --force-recreate`.

---

## 6. Lärdomar och fallgropar

Det här gick fel under utvecklingen. Läs avsnittet innan du ändrar i pipeline.py.

1. **Claude Haiku 5.5 och Sonnet 5.5 tänker som standard.** Tänkandet räknas mot `max_tokens`, och om utrymmet tar slut blir svaret tomt eller avklippt. Det var orsaken till de tre första misslyckade körningarna. Så här ska tänkandet styras:
   - Haiku 5.5: `thinking: {"type": "disabled"}`.
   - Sonnet 5.5: `thinking: {"type": "between_tools"}`. Sonnet 5.5 avvisar `disabled` med fel 400.
   - Opus 5.5: tänkandet kan inte stängas av.
   - Logiken finns i `_thinking_off()` och skickas via `extra_body`. Vid byte till en ny modell, kontrollera vad den accepterar i dokumentationen på https://platform.claude.com/docs/en/build-with-claude/thinking.
2. **Be inte modellen om JSON med långa texter.** Styckebrytningar i JSON-strängar gav ogiltig JSON, och avklippta svar gick inte att tolka. Radbaserade format som tolkas med förlåtande reguljära uttryck fungerar mycket bättre.
3. **"Upp till 15" tolkades snålt.** Utan tänkande valde Haiku bara 2 nyheter. Skriv exakt antal och förklara med exempel vad en "händelse" är. Haiku slog annars ihop allt per sektion, vilket gav 3 jättenyheter.
4. **Spara modellens råsvar.** Kolumnen `runs.debug` och rutan **Claudes grupperingssvar** på statussidan gjorde det möjligt att se vad som faktiskt hände.
5. **Filen ska heta `.env`.** När den hette `env` ignorerades den helt. File Station och Windows döljer filer som börjar med punkt, så använd `ls -la` i SSH för att se dem.
6. **Port 8090 används av vinkällarappen,** därför använder den här appen 8091.
7. **Flöden som inte fungerar:**
   - Guardian svarar 403 på anrop från servrar.
   - Euronews svarade 406.
   - NHK:s engelska flöde gav 404 och det japanska 0 artiklar.
   - AP och Reuters har inga öppna RSS-flöden och blockerar hämtning (403 och 401). Sedan version 25 hämtas de via Google News-sökningar (`site:apnews.com`, `site:reuters.com`). De ger bara rubriker: ingressen är rubriken igen och länken går via Google till en samtyckessida.
     - `fetch.title_only(url)` känner igen sådana länkar (`news.google.com`). För dem tas " - AP News" bort ur rubriken, ingressen töms och artikeltexten hämtas aldrig.
     - I grupperingen märks de `[bara rubrik]`, och varje händelse måste ha minst en artikel med text. I skrivningen läggs de sist och har texten "(bara rubriken finns)".
     - Består en händelse ändå bara av rubrik-artiklar hoppas den över, och körningens meddelande säger "N händelser hoppades över (bara rubriker)".
     - Så bedöms om det räcker: titta efter några körningar på hur ofta AP och Reuters finns bland nyheternas källor och hur många händelser som hoppas över. Hoppas många över, eller kommer de nästan aldrig med, ger de för lite och kan tas bort ur `feeds.txt`.
   - The Telegraph svarar 402 på sina RSS-flöden. Sedan version 35 hämtas den via Google News (`site:telegraph.co.uk`) och ger bara rubriker, precis som AP och Reuters.
   - WSJ:s eget flöde (feeds.a.dj.com) gav inga artiklar från det senaste dygnet. Sedan version 36 hämtas WSJ via Google News och ger bara rubriker.
   - The Spectator: flödet ger 404 efter flytten till spectator.com.
   - Epoch Times `news/feed` är ett långsamt urval med artiklar upp till en månad gamla och gav bara 1 artikel per dygn. Sedan version 37 används `world/feed` och `china/feed`.
   - Ersättare som fungerar: Sky News och Japan Times.
   - Testade i december 2026 utan att fungera: News24, Mail & Guardian, The East African, El Universal, SvD Näringsliv, Affärsvärlden, Yahoo Finance och Les Echos.
   - Testa nya flöden inifrån containern på NAS:en. Vissa sajter blockerar servrar men inte vanliga datorer.
   - Africanews och Financial Times ger bara ingress, eftersom artikelsidorna är blockerade eller ligger bakom betalvägg. De bidrar ändå till grupperingen. Nyheten skrivs då utifrån ingressen och de andra källornas text.
   - Grupperingen fick tidigare högst 500 artiklar, och vardagskvällarna nådde gränsen redan med 25 flöden. Då föll de äldsta artiklarna bort utan att det märktes. Gränsen är nu `MAX_ARTICLES` (800), och när den nås står det i körningens meddelande. Nås den ofta bör den höjas eller några flöden tas bort.
8. **POP3 på port 110** kräver STLS-stöd i mejlservern för kryptering. Om det inte fungerar är det bättre att öppna 995 och använda `ssl` än att välja `none`.

---

## 7. Kostnad

En körning med 15 nyheter och Haiku 5.5 drar ungefär 85 000–90 000 tokens in och 10 000–11 000 ut. Två körningar per dag blir några tior i månaden. Det faktiska beloppet finns i Claude Console. Sätt en utgiftsgräns i Console under Settings → Limits.

Sedan version 28 räknar appen ut kostnaden för varje körning (`app/cost.py`):
- Varje API-anrop räknas med sin modells listpris, så att grupperingen (Haiku) och skrivandet (Sonnet) får rätt pris. Priserna står i `cost.PRICES` och kan ändras med `MODEL_PRICES`.
- Haiku 5.5 har ett högre pris för prompter över 100 000 tokens. Grupperingen med 24 timmar och upp till 1 500 artiklar kan hamna där.
- Kostnaden sparas i `runs.cost_usd`. Den blir `NULL` (okänd) om något anrop gick till en modell utan känt pris, och för körningar före version 28.
- Status visar månadens kostnad med en prognos för hela månaden, förra månaden, snitt per körning och en tabell per månad.
- `COST_ALERT_USD` ger ett larmmejl när månadens kostnad når gränsen. Larmet markeras med `runs.cost_alert`, så att det kommer högst en gång per månad. Misslyckas mejlet görs ett nytt försök vid nästa körning.
- Beloppen är uppskattningar från listpris. Rabatter, skatt och växelkurs syns bara i Claude Console.

**Saldo (version 29).** API:t visar inte kontots saldo, så det anges för hand på Status (`POST /saldo`) efter varje påfyllning och sparas i tabellen `credit`.
- `cost.balance()` ger det beräknade saldot: senast angivna belopp minus `cost_usd` för körningarna som startat efter det. Körningar med okänd kostnad räknas och visas, men dras inte av.
- `cost.per_day()` är snittkostnaden per körning de senaste 30 dagarna gånger antalet `RUN_TIMES`. Status visar hur många dagar saldot räcker.
- `_credit_alert()` mejlar `MAIL_TO` när saldot är under `CREDIT_ALERT_USD`, en gång per angivet saldo (`credit.alerted`).
- Saldot räknar bara den här appen. Används samma Claude-konto till annat blir det för högt, så stäm av mot Console ibland.
- Larmet när krediterna faktiskt är slut (version 11) finns kvar och bygger på API:ts felkod, inte på den här uppskattningen.

---

## 8. Utveckla och testa

**Lokalt utan Docker:**
```
pip install -r requirements.txt
export DB_PATH=./data/nyheter.db FEEDS_FILE=./feeds.txt ANTHROPIC_API_KEY=...
uvicorn app.main:app --port 8091
```

**Automatiska tester:** testerna ligger i `tests/` och körs med pytest:
```
pip install -r requirements-dev.txt
python -m pytest -v
python -m pytest --cov=app --cov-report=term-missing   # med täckning per modul
```
- De körs utan nätverk, API-nyckel och SMTP. Täckningen var 94 % i version 19.
- En fil per område:

| Fil | Testar |
|---|---|
| `test_fetch.py` | RSS-tolkning, tidsgräns, max 30 poster, flödesstatus, headers, artikeltext och fallback till ingressen |
| `test_claude.py` | `_thinking_off()` per modell, vilka parametrar som skickas, tolkningen av grupperingen och av nyheterna |
| `test_repeats.py` | Förra utskickets nyheter i grupperingen, uppdateringar |
| `test_billing.py`, `test_health.py` | Kreditlarmet och hälsokontrollen |
| `test_articles.py` | Gränsen `MAX_ARTICLES` |
| `test_ask.py` | Frågor via mejl: tolkning, sökning, svar utan källor, gränser per prenumerant och totalt, MAIL_TO utan gräns, fel, kostnad |
| `test_inbox.py` | Prenumeration med dubbel bekräftelse, POP3-uppkopplingen och fel |
| `test_mailer.py` | SMTP-uppkopplingen (starttls/ssl/none), ett mejl per mottagare, mejlrubriker |
| `test_balance.py` | Saldot: tolkning av belopp, beräkning, dagar kvar, formuläret på Status, saldolarm en gång per angivet saldo |
| `test_cost.py` | Kostnad per anrop och körning, egna priser, kostnadsavsnittet på Status, kostnadslarm en gång per månad |
| `test_sources.py` | Sidan Källor: nyheter per källa och period, träffandel, borttagna källor, bara rubrik |
| `test_settings.py` | Sidan Inställningar: lagring, alla inställningar, inga hemligheter |
| `test_title_only.py` | Källor med bara rubriker (AP och Reuters via Google News) i grupperingen och skrivandet |
| `test_sections.py` | Sektionsval via mejl, tolkning av val, filtrering per mottagare, länkar i mejlet, välkomstmejlet, Status-sidan |
| `test_web.py` | Webbsidorna och knapparna via FastAPI:s testklient (utan schemaläggaren), escaping |
| `test_dbbackup.py` | Säkerhetskopian: kontroll, komprimering, larm vid trasig kopia eller SSH-fel, gallring |
| `test_watchdog.py` | Vakten: utebliven körning, appen svarar inte, stoppad schemaläggare, mejl när allt fungerar igen, `/health` |
| `test_schedule.py`, `test_version.py` | Schemat och versionsnumret |

- `tests/conftest.py` byter ut `pipeline.fetch_feeds`, `pipeline.article_body` och `mailer._smtp` mot falska versioner.
- API:t testas med det riktiga Anthropic-SDK:t mot en falsk HTTP-server (`MockTransport`). Felsvar som 402 och 429 tolkas därför exakt som i drift.
- Fixturen `app` ger varje test en egen tom databas. `app.api(gruppering, skrivning)` styr vad API:t svarar, och `app.run()` kör en körning och returnerar raden i `runs`. `app.prompts` och `app.bodies` innehåller vad som skickades till API:t. `app.feeds(ok, fel)` låtsas att så många flöden fungerade respektive gav fel, för att testa hälsokontrollen.
- `test_fetch.py` kör den riktiga `fetch.py` mot en falsk webbserver (`httpx.MockTransport`). Observera att `fetch.py` använder `httpx`, medan Anthropic-SDK:t använder `httpx2`.
- Nya tester skrivs på samma sätt.

**GitHub Actions:** `.github/workflows/tests.yml` kör testerna med Python 3.12 vid varje pull request och vid push till `main`, och visar täckningen per modul i loggen. Resultatet syns i pull requesten. Observera att Anthropic-SDK:t 2.x använder `httpx2` i stället för `httpx`, och att `requirements.txt` inte låser versionen.

**Driftsätta en ny version på NAS:en:**
1. Ersätt `app/` och vid behov `feeds.txt` och `requirements.txt` i `/share/Container/nyhetsapp/`. Rör inte `.env` och `data/`.
2. Kör `docker compose up -d --build --force-recreate`.
3. Klicka på **Uppdatera nu** och kontrollera statussidan. Där står också vilken appversion som körs.

**Loggar:** `docker logs nyhetsapp --tail 100`

---

## 9. Idéer för framtiden

- **Veckosammanfattning:** ett extra mejl på söndagar med veckans största händelser, byggt av de sparade nyheterna.
- **Bevakning:** mejla till exempel "bevaka Ukraina" och få ett kort mejl när något nytt om ämnet dyker upp i flödena. Bygger på frågefunktionen och arkivet. Behöver en gräns per prenumerant, som frågorna, och ett sätt att avsluta en bevakning.
- **Central kostnadshantering:** om fler appar i hemnätverket börjar använda samma Claude-konto stämmer inte saldot på Status längre, eftersom det bara räknar den här appen. Då kan varje app skicka sin kostnad per körning till en gemensam tjänst (på en server eller Pi i nätverket) som håller saldot och larmar. Inte aktuellt så länge bara nyhetsappen använder kontot.

---

## 10. Versionshistorik

| Version | Ändring |
|---|---|
| 1 | Första versionen: RSS, gruppering och skrivande via JSON, webbsida, statussida. Porten ändrades därefter från 8090 till 8091. |
| 2 | JSON tolkas med `strict=False` (styckebrytningar), webbläsarlika headers |
| 3 | Radformat i stället för JSON |
| 4 | Tänkandet avstängt (grundorsaken till tomma och avklippta svar) |
| 5 | "Exakt 15", förlåtande tolkning, felsökningsvy för grupperingssvaret |
| 6 | En rad per händelse med beskrivning, tänkande påslaget i grupperingen |
| 7 | Kortare texter, sammanslagna källor, Sky News och Japan Times |
| 8 | Mejlutskick via SMTP, testmejl |
| 9 | Prenumeration via subscribe/unsubscribe (POP3), ett mejl per mottagare, brevlådan läses 30 min före utskick |
| 10 | Separata modeller per steg: `CLUSTER_MODEL` (Haiku) och `WRITE_MODEL` (Sonnet), 13 december 2026 |
| 11 | Larmmejl till `MAIL_TO` när krediterna är slut eller utgiftsgränsen är nådd, ett per avbrott, 13 december 2026 |
| 12 | Automatiska tester med pytest i `tests/`, körs av GitHub Actions vid varje pull request, 13 december 2026 |
| 13 | Dubbel bekräftelse för prenumerationer. Personliga uppgifter borttagna ur repot inför publicering. 13 december 2026 |
| 14 | Hälsokontroll: larmmejl till `MAIL_TO` när en körning misslyckas eller minst 30 % av flödena ger fel, ett per problem och avbrott, 13 december 2026 |
| 15 | Appens version visas på statussidan (`config.VERSION`), 13 december 2026 |
| 16 | Gränsen för antal artiklar i grupperingen höjd från 500 till 800 och inställbar (`MAX_ARTICLES`), med en markering på statussidan när den nås. Nio nya källor: Africanews, Daily Maverick och Premium Times (Afrika), El País América, MercoPress och Agência Brasil (Latinamerika), Dagens industri, CNBC World och Financial Times (ekonomi), 13 december 2026 |
| 17 | Brevlådan läses en gång i timmen (`POP3_CHECK_MINUTES`) i stället för 30 minuter före varje utskick, 13 december 2026 |
| 18 | Undvika upprepningar: förra utskickets nyheter skickas med till grupperingen, och en händelse som tas med igen märks som **Uppdatering** och skrivs med fokus på det nya, 13 december 2026 |
| 19 | 69 nya tester (totalt 113, täckning 94 %), bland annat för hämtningen, webbsidan och SMTP/POP3. Rättat: citattecken blev kvar i rubriken när Claude skrev den med fetstil. 13 december 2026 |
| 20 | Vakt på en annan NAS (`app/watchdog.py`, `docker-compose.watchdog.yml`) som larmar när appen inte svarar, en körning uteblir eller schemaläggaren har stannat. Ny sida `/health`. 13 december 2026 |
| 21 | Sektioner per prenumerant: välj med mejlet "sektioner sverige ekonomi" eller via länkarna i nyhetsmejlet, beskrivet i välkomstmejlet. Utskicket filtreras per mottagare. Valen syns på Status-sidan. 14 december 2026 |
| 22 | Utskickade nyheter sparas i ett år i stället för 30 dagar, inställbart med `KEEP_STORIES_DAYS` och `KEEP_ARTICLES_DAYS`. 16 december 2026 |
| 23 | `KEEP_STORIES_DAYS` 0 eller -1 betyder att utskickade nyheter aldrig raderas. 16 december 2026 |
| 24 | Ny sida Inställningar (`/installningar`) som listar alla inställningar och visar hur länge data sparas, med länk från startsidan och Status. 16 december 2026 |
| 25 | AP och Reuters via Google News. De ger bara rubriker, som räknas som extra källor i grupperingen men aldrig ensamma blir en nyhet. 16 december 2026 |
| 26 | Säkerhetskopia av databasen varje natt till vaktens maskin (`app/dbbackup.py`), via en SSH-nyckel som bara kan läsa databasen. 16 december 2026 |
| 27 | Ny sida Källor (`/kallor`) med statistik per källa: hur ofta varje källa kommer med i nyheterna och hur många av dess artiklar som används. 16 december 2026 |
| 28 | Kostnad per körning från tokens och listpris per modell, översikt på Status (månad, prognos, snitt, per månad) och kostnadslarm `COST_ALERT_USD`. 16 december 2026 |
| 29 | Beräknat saldo på Claude-kontot: anges på Status, minskas med körningarnas kostnad, visar hur många dagar det räcker och larmar under `CREDIT_ALERT_USD`. 16 december 2026 |
| 30 | Frågor via mejl ("fråga: ...") som Claude besvarar utifrån de utskickade nyheterna, med källor. 3 frågor per prenumerant och dygn, 20 totalt, ingen gräns för `MAIL_TO`. Brevlådan läses var 10:e minut. 16 december 2026 |
| 31 | Svaret på en fråga innehåller bara svaret, utan hänvisningar och källista. 16 december 2026 |
| 32 | Frågor i HTML-mejl utan textdel hittas, och citat från svarsmejl tas bort. 17 december 2026 |
| 33 | Alla RSS-artiklar och deras texter sparas (`KEEP_ARTICLES_DAYS` 0 eller -1 = för alltid) i ett fulltextindex (FTS5). Frågor söker också i dem och får utdrag ur källartiklarna bakom de utskickade nyheterna. Larm när disken för säkerhetskopiorna börjar bli full. 17 december 2026 |
| 34 | Följdfrågor: svara på ett svarsmejl så får Claude de senaste frågorna och svaren i tråden. Fråga och svar sparas i 7 dagar (`ASK_CONTEXT_DAYS`). Svaret kommer i samma mejltråd. 17 december 2026 |
| 35 | Nya källor: The Telegraph (via Google News, bara rubriker) och Epoch Times (med artikeltext), för att bredda perspektivet, bland annat på Kina. 17 december 2026 |
| 36 | Fler borgerliga och konservativa källor för en bredare blandning: SvD (bara början av artiklarna), Die Welt, Le Figaro, New York Post, Fox News och WSJ (via Google News, bara rubriker). 17 december 2026 |
| 37 | Epoch Times hämtas från världs- och Kinaflödena i stället för `news/feed`, som bara gav en artikel per dygn. 17 december 2026 |
| 38 | Ny prenumerant får dagens nyhetsmejl direkt efter välkomstmejlet om dagens körning redan har gått. 20 december 2026 |
