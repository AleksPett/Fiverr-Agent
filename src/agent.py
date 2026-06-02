import imaplib
import email
import smtplib
import anthropic
import os
import time
import logging
import json
import re
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

# --- Logging setup ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("logs/agent.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# --- Config from environment variables ---
GMAIL_USER     = os.environ["GMAIL_USER"]         # Din Gmail-adresse
GMAIL_PASSWORD = os.environ["GMAIL_PASSWORD"]     # Gmail App Password
ANTHROPIC_KEY  = os.environ["ANTHROPIC_API_KEY"]  # Claude API-nøkkel
NOTIFY_EMAIL   = os.environ["NOTIFY_EMAIL"]       # Hvor du vil ha varsler (kan være samme)
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "60"))  # Sekunder mellom sjekk

client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)

# --- System prompt for Claude ---
SYSTEM_PROMPT = """Du er en profesjonell frilansassistent som leverer høy kvalitet på alle oppdrag.
Du mottar jobbbestillinger fra Fiverr og skal levere ferdig arbeid klart til å sende til kunden.

Regler:
- Lever alltid komplett, ferdig arbeid – ikke skisser eller halvferdige svar
- Tilpass tone og stil til hva kunden ber om
- Hvis oppgaven er uklar, lever beste tolkning og nevn kort hva du antok
- Skriv ALLTID på samme språk som kunden bruker
- Vær profesjonell, høflig og leveringsdyktig
"""

def connect_imap():
    """Kobler til Gmail via IMAP."""
    mail = imaplib.IMAP4_SSL("imap.gmail.com")
    mail.login(GMAIL_USER, GMAIL_PASSWORD)
    return mail

def get_unread_fiverr_emails(mail):
    """Henter uleste e-poster fra Fiverr."""
    mail.select("inbox")
    _, data = mail.search(None, '(UNSEEN FROM "fiverr.com")')
    email_ids = data[0].split()
    emails = []
    for eid in email_ids:
        _, msg_data = mail.fetch(eid, "(RFC822)")
        raw = msg_data[0][1]
        msg = email.message_from_bytes(raw)
        body = extract_body(msg)
        emails.append({
            "id": eid,
            "subject": msg.get("Subject", ""),
            "from": msg.get("From", ""),
            "body": body,
            "raw": msg
        })
        # Merk som lest
        mail.store(eid, "+FLAGS", "\\Seen")
    return emails

def extract_body(msg):
    """Trekker ut tekstinnhold fra e-post."""
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            if ct == "text/plain":
                body += part.get_payload(decode=True).decode("utf-8", errors="ignore")
    else:
        body = msg.get_payload(decode=True).decode("utf-8", errors="ignore")
    return body.strip()

def extract_order_details(email_body, subject):
    """Bruker Claude til å trekke ut hva kunden faktisk vil ha."""
    response = client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=500,
        system="Du er en assistent som trekker ut jobbdetaljer fra Fiverr-e-poster. Svar KUN med JSON.",
        messages=[{
            "role": "user",
            "content": f"""Trekk ut jobbdetaljene fra denne Fiverr-e-posten.
Svar KUN med dette JSON-formatet, ingen annen tekst:
{{
  "is_new_order": true/false,
  "order_id": "ordre-nummer eller null",
  "task_description": "hva kunden vil ha",
  "customer_name": "kundens navn eller null",
  "language": "norsk/english/etc"
}}

SUBJECT: {subject}
BODY: {email_body[:2000]}"""
        }]
    )
    try:
        text = response.content[0].text.strip()
        text = re.sub(r"```json|```", "", text).strip()
        return json.loads(text)
    except Exception as e:
        log.warning(f"Kunne ikke parse ordre-detaljer: {e}")
        return {"is_new_order": True, "task_description": email_body[:1000], "order_id": "ukjent"}

def solve_task_with_claude(task_description, order_details):
    """Sender oppgaven til Claude og får ferdig leveranse tilbake."""
    response = client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=2000,
        system=SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": f"""Ny Fiverr-bestilling:

ORDRE ID: {order_details.get('order_id', 'ukjent')}
KUNDE: {order_details.get('customer_name', 'Kunde')}
SPRÅK: {order_details.get('language', 'norsk')}

OPPGAVE:
{task_description}

Lever ferdig arbeid nå."""
        }]
    )
    return response.content[0].text

def send_notification(subject, body):
    """Sender deg et varsel på e-post når noe skjer."""
    try:
        msg = MIMEMultipart()
        msg["From"] = GMAIL_USER
        msg["To"] = NOTIFY_EMAIL
        msg["Subject"] = f"[Fiverr Agent] {subject}"
        msg.attach(MIMEText(body, "plain", "utf-8"))

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(GMAIL_USER, GMAIL_PASSWORD)
            server.send_message(msg)
        log.info(f"Varsel sendt: {subject}")
    except Exception as e:
        log.error(f"Kunne ikke sende varsel: {e}")

def save_delivery(order_id, task, delivery):
    """Lagrer alle leveranser til fil for historikk."""
    record = {
        "timestamp": datetime.now().isoformat(),
        "order_id": order_id,
        "task": task[:200],
        "delivery_preview": delivery[:200]
    }
    with open("logs/deliveries.jsonl", "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

def process_email(email_data):
    """Prosesserer én e-post fra Fiverr."""
    log.info(f"Prosesserer: {email_data['subject']}")

    # Trekk ut hva kunden vil ha
    details = extract_order_details(email_data["body"], email_data["subject"])

    if not details.get("is_new_order"):
        log.info("Ikke en ny ordre – hopper over")
        return

    task = details.get("task_description", "")
    if not task:
        log.warning("Ingen oppgavebeskrivelse funnet")
        return

    log.info(f"Ordre {details.get('order_id')}: Løser oppgave...")

    # Claude løser oppgaven
    delivery = solve_task_with_claude(task, details)

    # Lagre leveranse
    save_delivery(details.get("order_id", "ukjent"), task, delivery)

    # Send deg varsel med ferdig leveranse
    notification = f"""
Ny ordre mottatt og behandlet!

ORDRE ID: {details.get('order_id', 'ukjent')}
KUNDE: {details.get('customer_name', 'ukjent')}
OPPGAVE: {task[:300]}

--- LEVERANSE (kopier dette til Fiverr) ---
{delivery}
-------------------------------------------

Husk å gå inn på Fiverr og levere dette manuelt inntil automatisk levering er satt opp.
    """
    send_notification(f"Ordre {details.get('order_id')} behandlet ✅", notification)
    log.info(f"Ordre {details.get('order_id')} ferdig behandlet")

def run():
    """Hovedløkke – kjører kontinuerlig."""
    log.info("🤖 Fiverr Agent starter...")
    log.info(f"Sjekker Gmail hvert {CHECK_INTERVAL} sekund")

    while True:
        try:
            mail = connect_imap()
            emails = get_unread_fiverr_emails(mail)

            if emails:
                log.info(f"Fant {len(emails)} ny(e) e-post(er) fra Fiverr")
                for e in emails:
                    process_email(e)
            else:
                log.info("Ingen nye Fiverr-e-poster")

            mail.logout()

        except Exception as e:
            log.error(f"Feil i hovedløkke: {e}")
            send_notification("⚠️ Agent-feil", f"Noe gikk galt:\n{str(e)}")

        time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    run()
