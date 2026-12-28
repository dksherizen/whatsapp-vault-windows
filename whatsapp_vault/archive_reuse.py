"""Private month summaries and publication receipts for incremental live archives."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

# Bump on a change to the page format, independent of the desktop app version.
ARCHIVE_FORMAT = 4
# A Media.md layout change can reuse the saved chat/month totals, CSVs and
# transcripts. Only re-read the rows with attachments on the first refresh.
_MEDIA_FORMAT = 1


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def month_bounds(month):
    y, m = map(int, month.split("-"))
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=timezone.utc)
    # Python datetimes round to microseconds. Include the boundary rows and
    # check their rendered month before emitting them.
    return start.timestamp() - 0.000001, end.timestamp()


class ArchiveReuse:
    def __init__(self, saved, previous, filtered, cache="", time_zone=None):
        self.previous = previous
        self.filtered = filtered
        self.months_reused = self.messages_reused = 0
        self.reused = {}
        self.dirty = {}
        self.old = {}
        self.data = {"format": ARCHIVE_FORMAT, "time_zone": time_zone, "media_format": _MEDIA_FORMAT, "filtered": filtered, "months": {}}
        self.media = {}
        self.stamps = {}
        self.old_stamps = {}
        if not (saved and previous and cache):
            return
        try:
            cached = json.loads(cache)
            # A private receipt binds both the summary and the exact public
            # path/hash map. Never restore metadata supplied by a sync client.
            if (cached["format"] == ARCHIVE_FORMAT and cached["filtered"] == filtered and cached.get("time_zone") == time_zone
                    and saved == self._receipts(cached, previous)):
                self.old = cached
                self.old_stamps = cached.get("stamps", {})
        except (TypeError, KeyError, ValueError, RecursionError):
            pass

    def _receipts(self, data, hashes):
        binding = _digest([data, hashes])
        return "\n".join(_digest([binding, k]) for k in sorted(data["months"]) or ["empty"])

    def receipts(self, hashes):
        self.data["stamps"] = self.stamps
        return self._receipts(self.data, hashes)

    def cache(self):
        return json.dumps(self.data, separators=(",", ":"), sort_keys=True)

    def prepare(self, stats, versions):
        ids = {str(cid): _digest([s["jid"], s["chat_name"], s["chat_type"], s["slug"]])
               for cid, s in stats.items()}
        self.data.update(ids=ids, versions=versions)
        if not self.old or "!" in versions:
            self.old = {}
            return
        old_ids = self.old["ids"]
        changed = {cid for cid in ids.keys() | old_ids.keys() if ids.get(cid) != old_ids.get(cid)}
        # An existing, newly included chat may predate version tracking.
        # The caller adds its historic months from the same pinned snapshot.
        old_versions = self.old["versions"]
        for month in old_versions.keys() | versions.keys() | self.old["months"].keys():
            before, after = old_versions.get(month, {}), versions.get(month, {})
            dirty = {cid for cid in before.keys() | after.keys() if before.get(cid) != after.get(cid)}
            dirty.update(changed.intersection(self.old["months"].get(month, {})))
            if dirty:
                self.dirty[month] = dirty
        return ids.keys() - old_ids.keys()

    def changed(self):
        if not self.old:
            return None
        for month, parts in self.old["months"].items():
            if month not in self.dirty:
                self.data["months"][month] = parts
                self.months_reused += 1
                self.messages_reused += sum(p["count"] for p in parts.values())
        return sorted(self.dirty)

    def observe(self, month, row, message):
        cid = str(message["chat_id"])
        parts = self.data["months"].setdefault(month, {})
        if cid not in parts:
            parts[cid] = dict(count=0, first=row[0], names=set(), media=0, links=0, enriched=0, shas={})
        part = parts[cid]
        part["count"] += 1
        part["last"] = row[0]
        if row[6]:
            part["names"].add(row[6])
        sha = message["media_sha256"]
        if sha:
            part["media"] += 1
            part["links"] += bool(message["media_rel_path"])
            if row[15]:  # media_ai_text precedes the additive reader columns
                part["enriched"] += 1
                kind = (message["kind"] or "").lower()
                if kind in ("voice", "image", "document"):
                    part["shas"].setdefault(kind, set()).add(sha)
            key = month, cid
            if key not in self.media:
                self.media[key] = hashlib.sha256()
            self.media[key].update(repr(tuple(message.values())).encode() + b"\n")

    def _keep(self, path):
        self.reused[path] = self.previous[path]

    def summarize(self, stats):
        months, enriched = [], {"voice": set(), "image": set(), "document": set()}
        refs = 0
        changed_media = set()
        for month, parts in sorted(self.data["months"].items()):
            path = f"by-month/{month[:4]}/{month}.csv"
            entry = dict(month=month, message_count=0, chat_count=len(parts), media_count=0, file_path=path)
            months.append(entry)
            if self.old and month not in self.dirty:
                self._keep(path)
            for cid, part in parts.items():
                st = stats[int(cid)]
                if isinstance(part["names"], set):
                    part["names"] = sorted(part["names"])
                    part["shas"] = {k: sorted(v) for k, v in part["shas"].items()}
                    if part["media"]:
                        part["media_hash"] = self.media[month, cid].hexdigest()
                if self.old and cid not in self.dirty.get(month, ()):
                    self._keep(f"{st['folder_path']}/{month}.csv")
                    self._keep(f"Chats/{st['slug']}/{month}.md")
                st["months"].add(month)
                st["first_iso"] = st["first_iso"] or part["first"]
                st["last_iso"] = part["last"]
                st["participants"].update(part["names"])
                st["message_count"] += part["count"]
                st["media_count"] += part["media"]
                if part["media"]:
                    st["media_months"][month] = part["media"]
                entry["message_count"] += part["count"]
                entry["media_count"] += part["links"]
                refs += part["enriched"]
                for kind, shas in part["shas"].items():
                    enriched[kind].update(shas)
        if self.old:
            if self.old.get("media_format") != _MEDIA_FORMAT:
                changed_media.update(stats)
            for month, dirty in self.dirty.items():
                for cid in dirty:
                    old = self.old["months"].get(month, {}).get(cid, {})
                    new = self.data["months"].get(month, {}).get(cid, {})
                    if (old.get("media_hash") != new.get("media_hash")
                            or self.data["ids"].get(cid) != self.old["ids"].get(cid)):
                        changed_media.add(int(cid))
            changed_media = {cid for cid in changed_media if cid in stats and stats[cid]["media_count"]}
            for cid, st in stats.items():
                if st["media_count"] and cid not in changed_media:
                    self._keep(f"Chats/{st['slug']}/Media.md")
        first = min((s["first_iso"] for s in stats.values() if s["first_iso"]), default="")
        last = max((s["last_iso"] for s in stats.values()), default="")
        return (months, stats, enriched, refs, first, last), changed_media
