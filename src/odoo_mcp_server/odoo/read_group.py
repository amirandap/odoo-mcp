"""One shape of grouped results for every Odoo version.

``read_group(domain, fields, groupby, lazy=False)`` is what Odoo 16 to 18 offer. Odoo 19
deprecates it for ``formatted_read_group`` and Odoo 20 reuses the name for a method with
other arguments and results, so from 19 on the new method is called and its rows are
converted back.
"""

import re
from collections.abc import Iterator, Sequence
from typing import Any

_FIELD_SPEC = re.compile(r"(\w+)(?::(\w+)(?:\((\w+)\))?)?")
_TIME_GRANULARITIES = {"hour", "day", "week", "month", "quarter", "year"}


def fields_to_describe(fields: Sequence[str], groupby: Sequence[str]) -> list[str]:
    """Fields whose type or default aggregator is needed to translate a classic call."""
    names = [spec for spec in groupby if ":" not in spec and "." not in spec]
    names += [spec for spec in fields if ":" not in spec and spec != "__count"]
    return names


class FormattedReadGroup:
    """A classic ``read_group`` call expressed as ``formatted_read_group``."""

    def __init__(self, fields: Sequence[str], groupby: Sequence[str], field_info: dict[str, dict]):
        self.groups = {}  # name in the result -> groupby specification
        for spec in groupby:
            is_date = field_info.get(spec, {}).get("type") in ("date", "datetime")
            self.groups[spec] = f"{spec}:month" if is_date else spec

        self.aggregates = {"__count": "__count"}  # name in the result -> aggregate specification
        for spec in fields:
            if spec == "__count":
                continue
            match = _FIELD_SPEC.fullmatch(spec)
            if match is None:
                self.aggregates[spec] = spec  # let Odoo explain what is wrong with it
                continue
            name, function, source = match.groups()
            if function:
                self.aggregates[name] = f"{source or name}:{function}"
            elif spec not in self.groups:
                info = field_info.get(name)
                if info is None:
                    self.aggregates[name] = f"{name}:sum"  # unknown field: Odoo names it in its error
                elif info.get("aggregator"):
                    self.aggregates[name] = f"{name}:{info['aggregator']}"

    def order(self, orderby: str | None) -> str | None:
        if not orderby:
            return None
        by_field = {spec.split(":")[0]: spec for spec in self.groups.values()}
        terms = []
        for term in orderby.split(","):
            name, *direction = term.split()
            spec = self.groups.get(name) or by_field.get(name) or self.aggregates.get(name) or name
            terms.append(" ".join([spec, *direction]))
        return ", ".join(terms)

    def classic_rows(self, rows: list[dict], domain: list) -> list[dict]:
        return [self._classic_row(row, domain) for row in rows]

    def _classic_row(self, row: dict, domain: list) -> dict:
        extra_domain = row["__extra_domain"]
        result: dict[str, Any] = {}
        dates = []
        for name, spec in self.groups.items():
            value = row[spec]
            if spec.partition(":")[2] in _TIME_GRANULARITIES:
                dates.append(name)
                value = value and value[1]  # [start, label]
            result[name] = value
        result.update({name: row[spec] for name, spec in self.aggregates.items()})
        result["__domain"] = [*extra_domain, *domain]
        if dates:
            result["__range"] = _date_ranges(result, dates, extra_domain)
        return result


def _date_ranges(row: dict, dates: Sequence[str], domain: list) -> dict[str, Any]:
    intervals = list(_intervals(domain))
    ranges: dict[str, Any] = {}
    for spec in dates:
        ranges[spec] = False
        if not row[spec]:
            continue  # records without a date
        field = spec.split(":")[0]
        for i, (start, end) in enumerate(intervals):
            if start[0] == field:
                ranges[spec] = {"from": start[2], "to": end[2]}
                del intervals[i]
                break
    return ranges


def _intervals(domain: list) -> Iterator[tuple[list, list]]:
    """Consecutive ``field >= start``, ``field < end`` conditions, as Odoo writes the period of a group."""
    leaves = [leaf for leaf in domain if isinstance(leaf, (list, tuple))]
    for start, end in zip(leaves, leaves[1:]):
        if start[0] == end[0] and start[1] == ">=" and end[1] == "<" and isinstance(start[2], str):
            yield list(start), list(end)
