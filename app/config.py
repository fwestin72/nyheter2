import os

# Appens version. Räkna upp vid varje ny version och lägg till en rad i versionshistoriken i UTVECKLING.md
# (ett test kontrollerar att de stämmer överens).
VERSION = "37"

TZ = "Europe/Stockholm"
DB_PATH = os.getenv("DB_PATH", "/data/nyheter.db")
FEEDS_FILE = os.getenv("FEEDS_FILE", "/app/feeds.txt")

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-haiku-5-5")
# Separata modeller per steg (tomt = använd CLAUDE_MODEL)
CLUSTER_MODEL = os.getenv("CLUSTER_MODEL", "") or CLAUDE_MODEL  # grupperingen: stor indata, Haiku räcker
WRITE_MODEL = os.getenv("WRITE_MODEL", "") or CLAUDE_MODEL      # skrivandet: här märks språket
HOURS_BACK = int(os.getenv("HOURS_BACK", "12"))
MAX_STORIES = int(os.getenv("MAX_STORIES", "15"))
MAX_ARTICLES_PER_STORY = int(os.getenv("MAX_ARTICLES_PER_STORY", "4"))
# Högst så många artiklar (de nyaste) skickas till grupperingen. Når en körning gränsen syns det på statussidan.
MAX_ARTICLES = int(os.getenv("MAX_ARTICLES", "800"))
# Så länge sparas utskickade nyheter (körningar och texter) respektive hämtade RSS-artiklar.
# KEEP_STORIES_DAYS 0 eller -1 = spara utskickade nyheter för alltid.
KEEP_STORIES_DAYS = int(os.getenv("KEEP_STORIES_DAYS", "365"))
KEEP_ARTICLES_DAYS = int(os.getenv("KEEP_ARTICLES_DAYS", "7"))


def _parse_times(value: str):
    times = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        h, m = part.split(":")
        times.append((int(h), int(m)))
    return times


RUN_TIMES = _parse_times(os.getenv("RUN_TIMES", "07:15,17:15"))

SECTIONS = ["Sverige", "Europa", "Världen", "Ekonomi"]


def load_feeds():
    """Läser feeds.txt: en rad per flöde, 'Källa | Region | URL'. # = kommentar."""
    feeds = []
    with open(FEEDS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) != 3:
                continue
            feeds.append(tuple(parts))
    return feeds

# Mejlutskick (lämna SMTP_HOST tomt för att stänga av)
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_SECURITY = os.getenv("SMTP_SECURITY", "starttls").lower()  # starttls | ssl | none
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
MAIL_FROM = os.getenv("MAIL_FROM", "")
MAIL_TO = os.getenv("MAIL_TO", "")
APP_URL = os.getenv("APP_URL", "")
# Hälsokontroll: larma MAIL_TO om minst så här många procent av flödena gav fel i en körning
FEED_ALERT_PERCENT = int(os.getenv("FEED_ALERT_PERCENT", "30"))
# Kostnad: larm till MAIL_TO när månadens kostnad når så här många dollar (0 = av)
COST_ALERT_USD = float(os.getenv("COST_ALERT_USD", "0"))
MODEL_PRICES = os.getenv("MODEL_PRICES", "")          # egna priser, "modell=in/ut,..." i USD per miljon tokens
USD_SEK = float(os.getenv("USD_SEK", "0"))             # växelkurs för att visa kronor (0 = bara dollar)
# Saldo: larm till MAIL_TO när det beräknade saldot (angivet på Status) är under så här många dollar (0 = av)
CREDIT_ALERT_USD = float(os.getenv("CREDIT_ALERT_USD", "2"))

# Vakten (python -m app.watchdog), körs på en annan maskin och övervakar appen via /health
WATCH_URL = os.getenv("WATCH_URL", "")                                     # t.ex. http://<nas>:8091
WATCH_INTERVAL_MINUTES = int(os.getenv("WATCH_INTERVAL_MINUTES", "10"))   # så här ofta kontrolleras appen
WATCH_DOWN_MINUTES = int(os.getenv("WATCH_DOWN_MINUTES", "20"))           # larm när appen inte svarat så här länge
WATCH_GRACE_MINUTES = int(os.getenv("WATCH_GRACE_MINUTES", "45"))         # larm när en körning inte startat så här länge efter utsatt tid
WATCH_STATE_FILE = os.getenv("WATCH_STATE_FILE", "/data/watchdog.json")

# Säkerhetskopia av databasen till en annan maskin (python -m app.dbbackup, körs där vakten körs)
BACKUP_TARGET = os.getenv("BACKUP_TARGET", "")                     # SSH-mål, t.ex. admin@<nas>
BACKUP_KEY = os.getenv("BACKUP_KEY", "")                           # SSH-nyckel, låst till db-dump på appens maskin
BACKUP_DIR = os.getenv("BACKUP_DIR", "/data/backup")               # här sparas nyheter-ÅÅÅÅ-MM-DD.db.gz
BACKUP_KEEP_DAYS = int(os.getenv("BACKUP_KEEP_DAYS", "14"))         # dagliga kopior som behålls
BACKUP_KEEP_MONTHS = int(os.getenv("BACKUP_KEEP_MONTHS", "12"))     # månadskopior (första i månaden) som behålls
BACKUP_MIN_FREE_PERCENT = int(os.getenv("BACKUP_MIN_FREE_PERCENT", "10"))  # larm när disken har mindre ledigt

# Prenumeration via mejl: appen läser brevlådan med POP3 (lämna POP3_HOST tomt för att stänga av)
POP3_HOST = os.getenv("POP3_HOST", "")
POP3_PORT = int(os.getenv("POP3_PORT", "110"))
POP3_SECURITY = os.getenv("POP3_SECURITY", "starttls").lower()  # starttls | ssl | none
POP3_USER = os.getenv("POP3_USER", "") or SMTP_USER
POP3_PASSWORD = os.getenv("POP3_PASSWORD", "") or SMTP_PASSWORD
POP3_CHECK_MINUTES = int(os.getenv("POP3_CHECK_MINUTES", "10"))  # läs brevlådan så här ofta
MAX_SUBSCRIBERS = int(os.getenv("MAX_SUBSCRIBERS", "50"))
# Frågor via mejl ("fråga: ..."), besvaras av Claude utifrån de utskickade nyheterna. MAIL_TO har ingen gräns.
ASK_PER_USER_DAY = int(os.getenv("ASK_PER_USER_DAY", "3"))   # frågor per prenumerant och dygn
ASK_MAX_PER_DAY = int(os.getenv("ASK_MAX_PER_DAY", "20"))    # frågor per dygn från alla prenumeranter tillsammans
ASK_MAX_STORIES = int(os.getenv("ASK_MAX_STORIES", "30"))    # så många nyheter får Claude läsa per fråga
ASK_DEEP_STORIES = int(os.getenv("ASK_DEEP_STORIES", "5"))   # för så många av dem tas utdrag ur källartiklarna med
ASK_MAX_ARTICLES = int(os.getenv("ASK_MAX_ARTICLES", "30"))  # så många andra sparade RSS-artiklar tas med
ASK_CONTEXT_DAYS = int(os.getenv("ASK_CONTEXT_DAYS", "7"))   # så länge sparas fråga och svar för följdfrågor
# Dubbel bekräftelse: en prenumeration gäller först när mottagaren svarat på bekräftelsemejlet
CONFIRM_DAYS = int(os.getenv("CONFIRM_DAYS", "7"))      # så länge gäller en bekräftelsekod
MAX_PENDING = int(os.getenv("MAX_PENDING", "20"))       # högst så många obekräftade åt gången (skydd mot missbruk)
