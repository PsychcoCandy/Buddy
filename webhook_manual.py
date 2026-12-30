"""Manual check for Buddy's intentionally disabled WhatsApp endpoint.

Run this only against a locally running app. It is not a pytest test and makes
no request during module import.
"""


def main():
    import requests

    response = requests.post(
        "http://127.0.0.1:5000/webhook",
        json={"event": "disabled-endpoint-check"},
        timeout=5
    )

    print("Status:", response.status_code)
    print("Expected: 404 (WhatsApp integration is disabled)")


if __name__ == "__main__":
    main()
