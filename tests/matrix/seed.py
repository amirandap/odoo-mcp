"""Seed a throwaway Odoo (16 to 20) for the version-matrix tests.

Piped into ``odoo shell`` by odoo_matrix.sh. Prints one ``MATRIX_JSON:`` line with
the logins and API keys it created. Test data only.
"""
import json
from datetime import datetime, timedelta

from odoo import fields

env = globals()["env"]  # provided by `odoo shell`


def mint(user):
    keys = env["res.users.apikeys"].with_user(user).sudo()
    expires = fields.Datetime.to_string(datetime.utcnow() + timedelta(days=30))
    try:
        return keys._generate("rpc", "matrix", expires)
    except TypeError:
        return keys._generate("rpc", "matrix")


def user(login, name, *groups):
    found = env["res.users"].search([("login", "=", login)])
    if found:
        return found
    field = "group_ids" if "group_ids" in env["res.users"]._fields else "groups_id"
    ids = [env.ref(g).id for g in ("base.group_user", *groups)]
    return env["res.users"].with_context(no_reset_password=True).create(
        {"name": name, "login": login, "email": login, "password": login, field: [(6, 0, ids)]}
    )


admin = env.ref("base.user_admin")
bob = user("bob@example.com", "Bob Boss")
alice = user("alice@example.com", "Alice Staff")
carol = user("carol@example.com", "Carol Sales", "sales_team.group_sale_salesman")
service = user("svc-mcp@example.com", "MCP Service", "hr.group_hr_manager", "hr_holidays.group_hr_holidays_manager")

dept = env["hr.department"].search([("name", "=", "Matrix")]) or env["hr.department"].create({"name": "Matrix"})
staff = {}
for u in (bob, alice, carol):
    emp = env["hr.employee"].search([("user_id", "=", u.id)], limit=1)
    staff[u.login] = emp or env["hr.employee"].create(
        {"name": u.name, "user_id": u.id, "work_email": u.login, "department_id": dept.id}
    )
staff["alice@example.com"].parent_id = staff["bob@example.com"]

out = {
    "users": {u.login: {"id": u.id, "api_key": mint(u)} for u in (admin, bob, alice, carol, service)},
    "employees": {login: e.id for login, e in staff.items()},
}
env.cr.commit()
print("MATRIX_JSON:" + json.dumps(out))
