import json
from time import monotonic, sleep
from urllib.request import Request, urlopen


def run():
    step = "create Ticket"
    try:
        payload = {"title": "Charged twice", "description": "Affects all customers"}
        url = "http://api:8000/tickets"
        request = Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            ticket = json.load(response)
            if response.status != 201 or ticket["status"] != "pending":
                raise ValueError("expected HTTP 201 and pending status")
        ticket_id = ticket["id"]
        print(f"Ticket {ticket_id} pending")
        step = f"poll Ticket {ticket_id}"
        deadline = monotonic() + 30
        while monotonic() < deadline:
            with urlopen(f"{url}/{ticket_id}", timeout=5) as response:
                ticket = json.load(response)
            if ticket["status"] != "pending":
                if (ticket["id"], ticket["status"], ticket["category"], ticket["priority"]) != (
                    ticket_id, "classified", "billing", "urgent"
                ):
                    raise ValueError("expected classified, billing, urgent")
                print(f"Ticket {ticket_id} classified as billing, urgent")
                return
            sleep(0.25)
        raise TimeoutError("still pending after 30 seconds")
    except Exception as error:
        raise SystemExit(f"Failed to {step} — {error}") from error


if __name__ == "__main__":
    run()
