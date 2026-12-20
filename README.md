# Nyhetsapp – världens nyheter sammanfattade på svenska

Appen hämtar RSS-flöden från drygt 30 redaktioner flera gånger per dag. Artiklar om samma händelse slås ihop, och Claude skriver en egen svensk text för varje nyhet. Källorna listas med länkar under varje nyhet. En händelse som redan har skickats kommer bara tillbaka om något väsentligt nytt har hänt, och märks då med "Uppdatering".

## Installation på QNAP (Container Station)

1. **Kopiera mappen** `nyhetsapp` till NAS:en med File Station, t.ex. till `/share/Container/nyhetsapp`.
2. **Skapa filen `.env`**: kopiera `.env.example` till `.env` och klistra in din API-nyckel efter `ANTHROPIC_API_KEY=`.
   Nyckeln ska bara finnas i den här filen, aldrig i chattar, mejl eller liknande.
3. **Slå på SSH** om det inte redan är på: Kontrollpanelen → Nätverks- och filtjänster → Telnet/SSH.
4. **Logga in och starta**:
   ```
   ssh admin@<qnap-ip>
   cd /share/Container/nyhetsapp
   docker compose up -d --build
   ```
   (På äldre Container Station heter kommandot `docker-compose`.)
   Containern dyker sedan upp i Container Station och startar automatiskt när NAS:en startar om.
5. **Öppna** `http://<qnap-ip>:8091` och klicka på **Uppdatera nu**. Första körningen tar några minuter.

## Användning

- **Startsidan** visar den senaste sammanfattningen. Tidigare sammanfattningar väljer du i rullistan, som visar de 30 senaste. Alla utskickade nyheter sparas i ett år (`KEEP_STORIES_DAYS`, sätt 0 eller -1 för att aldrig radera dem).
- **Inställningar** visar alla inställningar från `.env` med förklaringar, hur länge nyheterna sparas och hur stor databasen är. Lösenord och API-nyckel visas bara som "satt" eller "saknas".
- **Status** visar körningar, kostnaden (denna månad med prognos, förra månaden och per körning) och vilka flöden som fungerar. Sätt `COST_ALERT_USD` för att få ett mejl när månadens kostnad når en gräns.
- **Saldo**: skriv in saldot som Claude Console visar på Status efter varje påfyllning. Appen drar av kostnaden för varje körning, visar hur många dagar det räcker och mejlar när det är under `CREDIT_ALERT_USD` (2 dollar).
- **Källor** visar hur ofta varje källa kommer med i nyheterna under en vald period, och vilka källor som aldrig används. Använd den för att bedöma om en källa ska tas bort ur `feeds.txt`.
- **Ändra källor**: redigera `feeds.txt` och kör sedan `docker compose restart`.
- **Ändra tider, modell eller antal nyheter**: redigera `.env` och kör sedan `docker compose up -d --force-recreate`.
- **Uppdatera koden**: ersätt filerna och kör `docker compose up -d --build`.

## Mejlutskick

Efter varje lyckad körning kan appen mejla sammanfattningen till dig. Fyll i SMTP-raderna i `.env` (se `.env.example`):

- `SMTP_HOST`: din mejlserver, t.ex. det namn Outlook använder för utgående post
- `SMTP_PORT=587` och `SMTP_SECURITY=starttls`
- `SMTP_USER` och `SMTP_PASSWORD`: samma inloggning som Outlook använder för att skicka
- `MAIL_FROM` och `MAIL_TO`: avsändare och mottagare

Kör sedan `docker compose up -d` och klicka på **Skicka testmejl** på Status-sidan. Om något är fel står felet där.
Om ett utskick misslyckas visas det i Info-kolumnen för körningen, men nyheterna finns kvar på webbsidan.

## Prenumeration via mejl

Fyll i `POP3_HOST` i `.env` (normalt samma server som `SMTP_HOST`). Appen läser då brevlådan för avsändaradressen var 10:e minut (`POP3_CHECK_MINUTES`):

- Den som mejlar **subscribe** (eller "prenumerera") får ett bekräftelsemejl.
- Först när mottagaren svarar på bekräftelsemejlet läggs adressen till och ett välkomstmejl skickas. Har dagens nyheter redan skickats ut får den nya prenumeranten dem direkt, i stället för att vänta till nästa dag. Ingen kan alltså anmäla någon annans adress. Den som inte svarar får inga fler mejl, och förfrågan tas bort efter 7 dagar.
- Den som mejlar **unsubscribe** (eller "avsluta") tas bort och får en bekräftelse.
- En prenumerant kan välja sektioner genom att mejla till exempel **sektioner sverige ekonomi**, och **sektioner alla** för att få allt igen. Sektionerna är Sverige, Europa, Världen och Ekonomi. Valet bekräftas med ett mejl. Välkomstmejlet förklarar hur det går till, och längst ner i varje nyhetsmejl finns länkar som skapar mejlet åt en.
- Prenumeranter och `MAIL_TO` kan ställa frågor: **fråga: vad har hänt med vapenvilan i Gaza?** i ämnesraden. Claude svarar utifrån de nyheter som har skickats ut och alla sparade artiklar från nyhetsflödena, även sådant som aldrig kom med i ett utskick. Mejlet innehåller bara svaret. Svara på svaret för att ställa en följdfråga, till exempel "och vad hände sedan?". Då minns Claude de senaste frågorna i samma tråd. Frågor och svar sparas i 7 dagar för det, sedan raderas texten. En prenumerant får ställa 3 frågor per dygn (`ASK_PER_USER_DAY`) och alla tillsammans 20 (`ASK_MAX_PER_DAY`). `MAIL_TO` har ingen gräns. En fråga kostar ungefär 2–3 cent.
- Den som valt sektioner får bara nyheter ur dem. Finns det inga nyheter i de valda sektionerna skickas inget mejl den gången.
- Ordet räcker i ämnesraden eller på första raden i mejlet. Autosvar, studsar och annat ignoreras.
- Alla lästa mejl raderas från brevlådan.

Varje mottagare får ett eget mejl, så ingen ser någon annans adress. Mejlen har en avregistreringslänk.
Adresserna i `MAIL_TO` får alltid mejl. Prenumeranterna och de som väntar på bekräftelse syns på Status-sidan. Där kan du också ta bort prenumeranter eller kontrollera brevlådan direkt, vilket är bra om någon väntar på att bekräftelsen ska gå igenom.

## Kostnad

Varje körning består av ett anrop som grupperar artiklarna och ungefär ett anrop per nyhet. Hur många tokens som går åt syns på Status-sidan, och det exakta beloppet ser du i Claude Console.
Sätt gärna en månadsgräns för utgifterna i Console (Settings → Limits) så att det aldrig kan bli dyrt av misstag.
Om krediterna tar slut eller månadsgränsen nås stoppas körningen, och adresserna i `MAIL_TO` får ett larmmejl (ett per avbrott). Saldot går inte att läsa av i förväg, så håll koll på det i Console under Settings → Billing.

Adresserna i `MAIL_TO` får också ett larmmejl om en körning misslyckas av något annat skäl, eller om minst 30 % av nyhetsflödena ger fel (gränsen ändras med `FEED_ALERT_PERCENT`). Även det kommer en gång per avbrott: nästa larm om samma problem skickas först när det har varit borta.
`claude-haiku-5-5` är billigast. Byt till `claude-sonnet-5-5` om du vill ha bättre texter.

## Vakt på en annan maskin

Appens egna larm fungerar inte om containern eller NAS:en har stannat. Därför finns en vakt som körs på en annan maskin och mejlar `MAIL_TO` om:
- appen inte har svarat på 20 minuter,
- en schemalagd körning inte har startat 45 minuter efter utsatt tid,
- appens schemaläggare är stoppad.

Du får ett mejl per avbrott, och ett nytt när allt fungerar igen.

Vakten behöver bara Pythons standardbibliotek och kan köras i Docker eller direkt med Python 3.12 eller senare.

### Med Docker, till exempel på en annan NAS
1. Kopiera `app/`, `Dockerfile`, `requirements.txt` och `docker-compose.watchdog.yml` till en mapp, till exempel `/share/Container/nyhetsvakt/`.
2. Skapa `.env` med `WATCH_URL=http://<appens-nas>:8091` samt samma `SMTP_*`, `MAIL_FROM` och `MAIL_TO` som appen. API-nyckeln behövs inte.
3. Kör `docker compose -f docker-compose.watchdog.yml up -d --build`.
4. Kontrollera med `docker logs nyhetsvakt` att det står "Kontroll: allt OK".

### Utan Docker, till exempel på en Raspberry Pi
Det här fungerar på Raspberry Pi OS (Lite räcker) och behöver varken Docker, pip eller root.
1. Kopiera `app/__init__.py`, `app/config.py`, `app/mailer.py` och `app/watchdog.py` till `~/nyhetsvakt/app/`.
2. Skapa `~/nyhetsvakt/vakt.env` (`chmod 600`) med samma innehåll som `.env` ovan, plus `WATCH_STATE_FILE=/home/<användare>/nyhetsvakt/watchdog.json` och `PYTHONUNBUFFERED=1`.
3. Skapa `~/.config/systemd/user/nyhetsvakt.service`:
   ```ini
   [Unit]
   Description=Nyhetsvakt
   After=network-online.target
   Wants=network-online.target

   [Service]
   WorkingDirectory=%h/nyhetsvakt
   EnvironmentFile=%h/nyhetsvakt/vakt.env
   ExecStart=/usr/bin/python3 -m app.watchdog
   Restart=always
   RestartSec=30

   [Install]
   WantedBy=default.target
   ```
4. Kör `loginctl enable-linger $USER` (så att tjänsten startar vid uppstart utan inloggning) och `systemctl --user enable --now nyhetsvakt`.
5. Kontrollera med `systemctl --user status nyhetsvakt` och `cat ~/nyhetsvakt/watchdog.json`.

Vakten läser `http://<appens-nas>:8091/health`, som också går att öppna i en webbläsare.

## Säkerhetskopia av databasen

`python -m app.dbbackup` hämtar en kopia av databasen via SSH, kontrollerar den och sparar den komprimerad. Kör den en gång per natt på vaktens maskin. Den behåller 14 dagliga kopior och en kopia per månad i ett år, och mejlar `MAIL_TO` om något går fel.

1. Skapa en nyckel på vaktens maskin: `ssh-keygen -t ed25519 -N "" -f ~/.ssh/nas_dbbackup`.
2. Lägg skriptet `db-dump.sh` på appens NAS (`chmod 700`, ägt av root):
   ```sh
   #!/bin/sh
   export PATH=/share/CACHEDEV1_DATA/.qpkg/container-station/bin:/usr/bin:/bin
   docker exec -i nyhetsapp python -c '
   import os, sqlite3, sys, tempfile
   fd, path = tempfile.mkstemp(suffix=".db"); os.close(fd)
   src = sqlite3.connect("file:/data/nyheter.db?mode=ro", uri=True)
   dst = sqlite3.connect(path); src.backup(dst); dst.close(); src.close()
   sys.stdout.buffer.write(open(path, "rb").read()); os.remove(path)'
   ```
3. Lägg till nyckeln i NAS:ens `authorized_keys`, låst till skriptet och vaktens adress:
   `command="/sökväg/db-dump.sh",from="<vaktens-ip>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... `
4. Lägg till i `vakt.env`: `BACKUP_TARGET=admin@<appens-nas>`, `BACKUP_KEY=/home/<användare>/.ssh/nas_dbbackup` och `BACKUP_DIR=/home/<användare>/nyhetsvakt/backup`.
5. Skapa `~/.config/systemd/user/nyhetsbackup.service` (som vaktens, men `Type=oneshot` och `ExecStart=/usr/bin/python3 -m app.dbbackup`) och `nyhetsbackup.timer` med `OnCalendar=*-*-* 04:15` och `Persistent=true`. Starta med `systemctl --user enable --now nyhetsbackup.timer`.

Återställ genom att stoppa appen, packa upp en kopia med `gunzip` till `data/nyheter.db` och starta appen igen.

## Säkerhet

Öppna inte port 8091 mot internet. Appen saknar inloggning och är tänkt att bara användas i ditt hemnätverk eller via VPN.
