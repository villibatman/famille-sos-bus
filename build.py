#!/usr/bin/env python3
"""Famille SOS — découpe nocturne des gros réseaux de bus.

Chaque nuit, GitHub lance ce script. Il demande au serveur Famille SOS la liste des
réseaux trop gros pour être lus en direct, télécharge leurs horaires officiels
(transport.data.gouv.fr, licence ODbL) et fabrique pour chacun un fichier <id>.bin :

    "FSB1" | taille de l'en-tête (4 octets) | en-tête gzip JSON | un bloc gzip JSON par arrêt
(position d'un bloc = 8 + taille de l'en-tête + son décalage)

L'en-tête contient les arrêts (avec la position de leur bloc), les lignes et les jours
de circulation. Le serveur ne lit ensuite que l'en-tête et les blocs des arrêts
demandés (requêtes HTTP « Range ») : quelques Ko au lieu de centaines de Mo.

Aucune donnée personnelle ici : seulement des horaires publics.
"""
import csv, datetime, gzip, hashlib, io, json, os, struct, sys, time, urllib.request, zipfile

API = os.environ.get("FAMILLE_PLUS", "https://atvrqumcisihwwbuhyio.supabase.co/functions/v1/famille-plus")
OUT = sys.argv[1] if len(sys.argv) > 1 else "out"
DAYS = 100           # jours de circulation calculés à l'avance
MAX_ZIP = 400e6      # au-delà, on laisse tomber


def get(url, data=None, timeout=300):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "famille-sos-bus/1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def rows(z, name):
    """Lignes d'un fichier du GTFS, en dictionnaires (BOM et espaces des en-têtes enlevés)."""
    if name not in z.namelist():
        return
    with z.open(name) as f:
        rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", errors="replace", newline=""))
        head = [h.strip() for h in next(rd, [])]
        for r in rd:
            if r:
                yield dict(zip(head, r))


def secs(t):
    p = t.strip().split(":")
    return int(p[0]) * 3600 + int(p[1]) * 60 + (int(p[2]) if len(p) > 2 else 0)


def gz(obj):
    return gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(), 6, mtime=0)


def build(net, zpath, out):
    t0 = time.time()
    z = zipfile.ZipFile(zpath)
    # arrêts (mêmes règles que le serveur : quais et arrêts généraux seulement)
    stops = []
    for r in rows(z, "stops.txt"):
        try:
            lat, lng = float(r.get("stop_lat", "")), float(r.get("stop_lon", ""))
        except ValueError:
            continue
        lt = r.get("location_type", "")
        if not r.get("stop_id") or (lt and lt not in ("0", "1")):
            continue
        parent = None if lt == "1" else (r.get("parent_station") or "@" + r["stop_id"])
        stops.append([r["stop_id"], (r.get("stop_name") or "Arrêt")[:120], lat, lng, r.get("stop_code") or None, parent])
    routes = []
    for r in rows(z, "routes.txt"):
        c, tc = r.get("route_color", ""), r.get("route_text_color", "")
        ok = lambda x: x if len(x) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in x) else None
        try:
            so = int(float(r.get("route_sort_order") or 0))
        except ValueError:
            so = 0
        routes.append([r["route_id"], (r.get("route_short_name") or r.get("route_long_name") or "?")[:20], r.get("route_long_name") or None, ok(c), ok(tc), so])
    # jours de circulation : d'hier à dans DAYS jours, en chaîne de 0/1 par service
    base = datetime.date.today() - datetime.timedelta(days=1)
    span = [base + datetime.timedelta(days=i) for i in range(DAYS + 1)]
    on = {}
    for r in rows(z, "calendar.txt"):
        a, b = r.get("start_date", ""), r.get("end_date", "")
        if len(a) != 8 or len(b) != 8:
            continue
        wd = [r.get(k) == "1" for k in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")]
        bits = on.setdefault(r["service_id"], [False] * len(span))
        for i, d in enumerate(span):
            k = d.strftime("%Y%m%d")
            if a <= k <= b and wd[d.weekday()]:
                bits[i] = True
    idx = {d.strftime("%Y%m%d"): i for i, d in enumerate(span)}
    for r in rows(z, "calendar_dates.txt"):
        i = idx.get(r.get("date", ""))
        if i is None:
            continue
        bits = on.setdefault(r["service_id"], [False] * len(span))
        bits[i] = r.get("exception_type") == "1"
    live = {s for s, b in on.items() if any(b)}
    # courses qui roulent dans la période
    trips = {}
    for r in rows(z, "trips.txt"):
        if r.get("service_id") in live:
            try:
                d = int(r.get("direction_id") or 0)
            except ValueError:
                d = 0
            trips[r["trip_id"]] = [r["trip_id"], r["route_id"], r["service_id"], (r.get("trip_headsign") or "")[:80], d]
    # horaires, rangés par arrêt ; le dernier arrêt d'une course ne prend personne
    by_stop, last = {}, {}
    for r in rows(z, "stop_times.txt"):
        tid = r.get("trip_id")
        if tid not in trips:
            continue
        t = r.get("departure_time") or r.get("arrival_time")
        if not t:
            continue
        try:
            seq, dep = int(r.get("stop_sequence") or 0), secs(t)
        except ValueError:
            continue
        by_stop.setdefault(r["stop_id"], []).append([tid, seq, dep, 1 if r.get("pickup_type") == "1" else 0])
        if seq >= last.get(tid, -1):
            last[tid] = seq
    # blocs par arrêt
    blocks, offs = [], {}
    for sid, lst in by_stop.items():
        tr, ti, st = [], {}, []
        for tid, seq, dep, np in sorted(lst, key=lambda x: x[2]):
            if tid not in ti:
                ti[tid] = len(tr)
                tr.append(trips[tid])
            st.append([ti[tid], seq, dep, 1 if np or seq == last[tid] else 0])
        b = gz({"tr": tr, "st": st})
        offs[sid] = (sum(len(x) for x in blocks), len(b))
        blocks.append(b)
    head = {
        "id": net["id"], "version": net["version"], "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "base": base.isoformat(), "stops": stops, "routes": routes,
        "svc": [[s, "".join("1" if x else "0" for x in on[s])] for s in sorted(live)],
        "blocks": {},
    }
    # positions relatives au début des blocs (juste après l'en-tête)
    head["blocks"] = {sid: [o, n] for sid, (o, n) in offs.items()}
    hb = gz(head)
    with open(out, "wb") as f:
        f.write(b"FSB1" + struct.pack(">I", len(hb)) + hb)
        for b in blocks:
            f.write(b)
    return {"version": net["version"], "built": head["built"], "size": os.path.getsize(out), "stops": len(stops),
            "with_times": len(by_stop), "trips": len(trips), "secs": round(time.time() - t0, 1)}


def main():
    os.makedirs(OUT, exist_ok=True)
    if os.environ.get("NETS_FILE"):
        nets = json.load(open(os.environ["NETS_FILE"]))
    else:
        nets = json.loads(get(API, json.dumps({"action": "bus_heavy"}).encode()))["nets"]
    index, fails = {}, {}
    for net in nets:
        nid = net["id"]
        if not all(c.isalnum() for c in nid):
            continue
        print(f"== {nid} {net.get('title', '')}", flush=True)
        zp = os.path.join(OUT, nid + ".zip")
        try:
            if net.get("local_zip"):
                zp = net["local_zip"]
            else:
                with urllib.request.urlopen(urllib.request.Request(net["gtfs_url"], headers={"User-Agent": "famille-sos-bus/1"}), timeout=600) as r, open(zp, "wb") as f:
                    n = 0
                    while True:
                        c = r.read(1 << 20)
                        if not c:
                            break
                        n += len(c)
                        if n > MAX_ZIP:
                            raise RuntimeError("fichier trop gros")
                        f.write(c)
            index[nid] = build(net, zp, os.path.join(OUT, nid + ".bin"))
            print("   ", index[nid], flush=True)
        except Exception as e:  # un réseau en panne ne bloque pas les autres
            fails[nid] = str(e)[:200]
            print("   ÉCHEC", e, flush=True)
        finally:
            if not net.get("local_zip") and os.path.exists(zp):
                os.remove(zp)
    with open(os.path.join(OUT, "index.json"), "w") as f:
        json.dump({"built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "nets": index, "fails": fails}, f, ensure_ascii=False)
    print("terminé :", len(index), "réseaux,", len(fails), "échecs")


if __name__ == "__main__":
    main()
