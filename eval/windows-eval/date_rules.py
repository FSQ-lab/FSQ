# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Reference calendar arithmetic and first-occurrence template replacement."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

from rule_support import BlockedRule


def date_for(label, now, *, role="from", from_label=None):
    if label == "tomorrow":
        return now + timedelta(days=1)
    if label == "next Monday":
        return now + timedelta(days=7 - now.weekday())
    if label == "this month":
        return now
    if label in {"5th next month", "10th next month", "11th next month"}:
        return datetime(now.year + int(now.month == 12), now.month % 12 + 1, int(label.split("th")[0]))
    if label == "this Saturday":
        return now + timedelta(days=5 - now.weekday())
    if label == "this Sunday":
        return now + timedelta(days=6 - now.weekday())
    if label == "next Friday":
        delta = 4 - now.weekday() + 7 if now.weekday() < 4 and from_label == "next Monday" else 4 - now.weekday() if now.weekday() < 4 else 11 - now.weekday()
        return now + timedelta(days=delta)
    if label == "first monday four months later":
        first = datetime(now.year + int(now.month >= 9), (now.month + 4) % 12, 1)
        return first + timedelta(days=(7 - first.weekday()) % 7)
    raise BlockedRule("relative_date_variant_not_implemented:" + role)


def format_date(template, day):
    months = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
    short = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    values = {
        "DoW": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[day.weekday()],
        "Month": short[day.month - 1],
        "DayD": str(day.day),
        "Year": str(day.year),
        "Month0D": f"{day.month:02d}",
        "month": months[day.month - 1].lower(),
        "MonthFull": months[day.month - 1],
        "Day0D": f"{day.day:02d}",
    }
    for key, value in values.items():
        template = template.replace("{" + key + "}", value, 1)
    return template


def get(config, now=None):
    rules = copy.deepcopy(config["rules"])  # Same returned rule, without mutating benchmark input.
    relative = rules["relativeTime"]
    now = now or datetime.now()
    if "to" not in relative:
        if relative["from"] not in {"tomorrow", "5th next month", "10th next month", "this month", "next Monday", "first monday four months later"}:
            raise BlockedRule("reference_relative_date_variant_not_implemented", "protocol")
        rules["expected"]["time"] = format_date(rules["expected"]["time"], date_for(relative["from"], now))
    else:
        if relative["from"] not in {"tomorrow", "this Saturday", "10th next month", "next Monday"} or relative["to"] not in {"tomorrow", "this Sunday", "11th next month", "next Friday"}:
            raise BlockedRule("reference_relative_date_variant_not_implemented", "protocol")
        for role in ("from", "to"):
            day = date_for(relative[role], now, role=role, from_label=relative["from"])
            rules["expected"][role] = format_date(rules["expected"][role], day)
    return rules
