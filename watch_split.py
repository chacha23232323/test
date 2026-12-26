import sys

import watch

MODE = sys.argv[1] if len(sys.argv) > 1 else ""
if MODE not in ("monitor", "booking"):
    raise SystemExit("usage: python watch_split.py monitor|booking")


def _no_auto_bookings(targets, lines):
    return {}


if MODE == "monitor":
    watch.load_auto_bookings = _no_auto_bookings
else:
    _lines = {}
    _original_load_highlighted_ids = watch.load_highlighted_ids
    _original_select_scan_targets = watch.select_scan_targets
    _original_scan_target = watch.scan_target

    def _load_highlighted_ids(targets, lines):
        _lines["value"] = lines
        return _original_load_highlighted_ids(targets, lines)

    def _select_scan_targets(targets, highlighted_ids, monitored_ids):
        base = _original_select_scan_targets(targets, highlighted_ids, monitored_ids)
        try:
            booking_ids = set(watch.load_auto_bookings(targets, _lines.get("value", [])))
        except ValueError:
            booking_ids = set()
        return [target for target in base if str(target["id"]) in booking_ids]

    def _scan_target(target, months_to_scan, previous_months, is_baseline, booking_days, *rest):
        booking_months = {day[:7] for day in booking_days}
        months = [(year, month) for year, month in months_to_scan
                  if f"{year:04d}-{month:02d}" in booking_months]
        return _original_scan_target(target, months, previous_months, is_baseline, booking_days, *rest)

    watch.load_highlighted_ids = _load_highlighted_ids
    watch.select_scan_targets = _select_scan_targets
    watch.scan_target = _scan_target
    watch.should_notify = lambda entry, highlighted_ids, monitored_ids: False
    watch.save_state = lambda state: None


if __name__ == "__main__":
    print(f"実行モード: {MODE}", flush=True)
    with watch.timed_step("監視全体"):
        watch.main(hourly=True)
