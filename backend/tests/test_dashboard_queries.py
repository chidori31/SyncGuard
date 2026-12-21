from app import api
from app import models as m
from app import services as svc
from app.access import Principal
from sqlalchemy import event


def test_dashboard_query_count(database):
    with database() as db:
        svc.run_demo(db)
    with database.begin() as db:
        src = db.get(m.Integration, svc.INTEGRATION_ID)
        for i in range(19):
            row = m.Integration(
                name=f"synthetic-{i}",
                organization_id=svc.ORG_ID,
                source_connector_id=src.source_connector_id,
                target_connector_id=src.target_connector_id,
            )
            db.add(row)
            db.flush()
            db.add(m.BusinessRule(name=f"rule-{i}", organization_id=svc.ORG_ID, integration_id=row.id))
    principal = Principal(svc.ORG_ID, "viewer")
    counts = []
    for route in (api.integrations, api.rules):
        with database() as db:
            queries = []
            event.listen(db.connection(), "before_cursor_execute", lambda *args: queries.append(args[2]))
            result = route(db, principal)
            assert len(result) == 20
            counts.append(len(queries))
            print(route.__name__, len(result), len(queries))
            if route == api.integrations:
                assert sum(r["open_incidents"] for r in result) > 0
                for item in result:
                    assert item == svc.integration_data(db, db.get(m.Integration, item["id"]))
    assert counts == [2, 1]
