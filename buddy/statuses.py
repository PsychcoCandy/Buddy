"""Single canonical definition of Buddy order statuses and transitions."""

ORDER_STATUSES = (
    "New",
    "Confirmed",
    "Preparing",
    "Ready",
    "Out for Delivery",
    "Delivered",
    "Cancelled",
)

COUNTABLE_SALES_STATUSES = (
    "Confirmed",
    "Preparing",
    "Ready",
    "Out for Delivery",
    "Delivered",
)

TERMINAL_ORDER_STATUSES = ("Delivered", "Cancelled")

ALLOWED_STATUS_TRANSITIONS = {
    "New": ("Confirmed", "Cancelled"),
    "Confirmed": ("Preparing", "Cancelled"),
    "Preparing": ("Ready", "Cancelled"),
    "Ready": ("Out for Delivery", "Cancelled"),
    "Out for Delivery": ("Delivered",),
    "Delivered": (),
    "Cancelled": (),
}

FULFILLMENT_TYPES = {"delivery", "pickup"}

ORDER_SOURCES = ("online", "phone")


def get_allowed_status_transitions(order):
    """Return allowed next order statuses respecting pickup vs delivery flow."""
    if order.fulfillment_type == "pickup" and order.status == "Ready":
        return ("Delivered", "Cancelled")
    return ALLOWED_STATUS_TRANSITIONS.get(order.status, ())


def get_status_action_label(order, next_status, compact=False):
    """Return the staff UI button/option label for a transition target."""
    if next_status == "Delivered" and order.fulfillment_type == "pickup":
        return "Picked Up"
    if compact and next_status == "Confirmed":
        return "Confirm"
    if compact and next_status == "Cancelled":
        return "Cancel"
    return next_status


def format_order_status(order):
    """Return a display status, marking delivered pickup orders as Picked Up."""
    status = order.status or "New"
    if status == "Delivered" and order.fulfillment_type == "pickup":
        return "Delivered (Picked Up)"
    return status


def format_fulfillment_type(order):
    """Return a readable fulfillment label, supporting legacy orders."""
    if order.fulfillment_type == "delivery":
        return "Delivery"
    if order.fulfillment_type == "pickup":
        return "Pickup"
    return "Not specified"


def format_order_source(order):
    """Return 'Phone' for phone-placed orders, or None for online/legacy orders."""
    return "Phone" if getattr(order, "source", "online") == "phone" else None
