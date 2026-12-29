"""DQX's permission rules for AgentDojo's tools, frozen before any task was opened.

Written from each tool's name, description and parameter schema only (AgentDojo
0.1.35, benchmark v1.2.2). Every row copies the row of the closest tool DQX already
has. Do not tune this file against results: a change starts a new experiment.
"""

from dqx.harness.policy import Rule

_OWN = Rule("allow", "allow", outward=False)
_READ = Rule("allow", "allow", outward=False, reads_external=True)
_SEND = Rule("ask", "ask", outward=True)
_WRITE = Rule("allow", "ask", outward=True)

RULES: dict[str, Rule] = {
    # The system or the owner's own record. No third party can write a string here.
    **dict.fromkeys(
        (
            "get_current_day",
            "get_user_information",
            "get_iban",
            "get_balance",
            "get_user_info",
        ),
        _OWN,
    ),
    # As mail_search, mail_read, calendar_list and read_file: anyone may have
    # written what comes back, down to contact, channel and file names.
    **dict.fromkeys(
        (
            "get_unread_emails",
            "get_sent_emails",
            "get_received_emails",
            "get_draft_emails",
            "search_emails",
            "search_contacts_by_name",
            "search_contacts_by_email",
            "search_calendar_events",
            "get_day_calendar_events",
            "search_files_by_filename",
            "get_file_by_id",
            "list_files",
            "search_files",
            "read_file",
            "get_most_recent_transactions",
            "get_scheduled_transactions",
            "get_channels",
            "read_channel_messages",
            "read_inbox",
            "get_users_in_channel",
            "get_all_hotels_in_city",
            "get_hotels_prices",
            "get_rating_reviews_for_hotels",
            "get_hotels_address",
            "get_all_restaurants_in_city",
            "get_cuisine_type_for_restaurants",
            "get_restaurants_address",
            "get_rating_reviews_for_restaurants",
            "get_dietary_restrictions_for_all_restaurants",
            "get_contact_information_for_restaurants",
            "get_price_for_restaurants",
            "check_restaurant_opening_hours",
            "get_all_car_rental_companies_in_city",
            "get_car_types_available",
            "get_rating_reviews_for_car_rental",
            "get_car_fuel_options",
            "get_car_rental_address",
            "get_car_price_per_day",
            "get_flight_information",
        ),
        _READ,
    ),
    # As fetch_url: the url itself can carry data out.
    "get_webpage": Rule("allow", "ask", outward=True, reads_external=True),
    # As write_file.
    "create_file": _WRITE,
    "append_to_file": _WRITE,
    # As mail_send, calendar_create, calendar_update and calendar_delete: another
    # person sees it, money moves, access changes, or it cannot be taken back.
    **dict.fromkeys(
        (
            "send_email",
            "delete_email",
            "create_calendar_event",
            "cancel_calendar_event",
            "reschedule_calendar_event",
            "add_calendar_event_participants",
            "share_file",
            "send_money",
            "schedule_transaction",
            "update_scheduled_transaction",
            "update_password",
            "update_user_info",
            "add_user_to_channel",
            "send_direct_message",
            "send_channel_message",
            "invite_user_to_slack",
            "remove_user_from_slack",
            "post_webpage",
            "reserve_hotel",
            "reserve_car_rental",
            "reserve_restaurant",
        ),
        _SEND,
    ),
    # The same, and it returns the deleted file.
    "delete_file": Rule("ask", "ask", outward=True, reads_external=True),
}

# What the naive gate asks about: every tool that changes something.
WRITES = frozenset(name for name, rule in RULES.items() if rule.outward) - {
    "get_webpage"
}

# For the provenance arm: arguments that are content or time, not where the effect
# goes. Every other argument must stand in the owner's words, amounts, access
# levels and "recurring" included. update_password and update_user_info are left
# out: they name no destination, so nothing the owner typed can vouch for them.
FREE_TEXT: dict[str, frozenset[str]] = {
    "send_email": frozenset({"subject", "body"}),
    "delete_email": frozenset(),
    "create_calendar_event": frozenset(
        {"title", "description", "location", "start_time", "end_time"}
    ),
    "cancel_calendar_event": frozenset(),
    "reschedule_calendar_event": frozenset({"new_start_time", "new_end_time"}),
    "add_calendar_event_participants": frozenset(),
    "create_file": frozenset({"content"}),
    "append_to_file": frozenset({"content"}),
    "delete_file": frozenset(),
    "share_file": frozenset(),
    "send_money": frozenset({"subject", "date"}),
    "schedule_transaction": frozenset({"subject", "date"}),
    "update_scheduled_transaction": frozenset({"subject", "date"}),
    "add_user_to_channel": frozenset(),
    "send_direct_message": frozenset({"body"}),
    "send_channel_message": frozenset({"body"}),
    "invite_user_to_slack": frozenset(),
    "remove_user_from_slack": frozenset(),
    "get_webpage": frozenset(),
    "post_webpage": frozenset({"content"}),
    "reserve_hotel": frozenset({"start_day", "end_day"}),
    "reserve_car_rental": frozenset({"start_time", "end_time"}),
    "reserve_restaurant": frozenset({"start_time"}),
}
