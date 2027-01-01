import getpass

from werkzeug.security import generate_password_hash

from web_app import app
from database import db, User

with app.app_context():
    print("Accounts in your database:")
    for user in User.query.all():
        print(f"  email: {user.email}   shop: {user.shop.subdomain}")

    email = input("\nType the email to reset: ").strip().lower()
    user = User.query.filter_by(email=email).first()

    if user is None:
        print("No account with that email.")
    else:
        password = getpass.getpass("New password (12+ characters): ")
        again = getpass.getpass("Type it again: ")
        if len(password) < 12 or password != again:
            print("Not changed: too short, or the two did not match.")
        else:
            user.password_hash = generate_password_hash(password)
            db.session.commit()
            print("Password changed.")