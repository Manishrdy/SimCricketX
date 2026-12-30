"""Give each legacy team's text ground a stadium record.

Adds rows to stadiums and stadium_revisions_v2 only. No schema change, teams
are not modified, and rerunning adds nothing.
"""


def run_migration(db, app):
    with app.app_context():
        from services.legacy_grounds import ensure_legacy_grounds
        created = ensure_legacy_grounds()
        if created:
            print(f'[Migration] add_legacy_grounds: created {created} legacy ground(s).')
