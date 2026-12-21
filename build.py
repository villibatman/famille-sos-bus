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
import array, csv, datetime, gzip, hashlib, io, json, os, struct, sys, time, urllib.request, zipfile

API = os.environ.get("FAMILLE_PLUS", "https://atvrqumcisihwwbuhyio.supabase.co/functions/v1/famille-plus")
OUT = sys.argv[1] if len(sys.argv) > 1 else "out"
DAYS = 100           # jours de circulation calculés à l'avance
MAX_ZIP = 400e6      # au-delà, on laisse tomber
FMT = 2              # change quand le contenu des fichiers change : le serveur relit tout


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
    # horaires, rangés par arrêt, en tableaux d'entiers (Île-de-France : ~20 millions de passages)
    # le dernier arrêt d'une course ne prend personne
    tids = list(trips)
    tnum = {t: i for i, t in enumerate(tids)}
    last = array.array("l", [-1]) * len(tids)
    last_stop = [None] * len(tids)
    by_stop = {}
    with z.open("stop_times.txt") as f:
        rd = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig", errors="replace", newline=""))
        head = [h.strip() for h in next(rd, [])]
        ci = {h: i for i, h in enumerate(head)}
        it, iseq, ist = ci["trip_id"], ci["stop_sequence"], ci["stop_id"]
        idep, iarr, ipk = ci.get("departure_time"), ci.get("arrival_time"), ci.get("pickup_type")
        n = len(head)
        for r in rd:
            if len(r) < n:
                continue
            k = tnum.get(r[it])
            if k is None:
                continue
            t = (r[idep] if idep is not None else "") or (r[iarr] if iarr is not None else "")
            if not t:
                continue
            try:
                seq, dep = int(r[iseq] or 0), secs(t)
            except ValueError:
                continue
            a = by_stop.get(r[ist])
            if a is None:
                a = by_stop[r[ist]] = array.array("l")
            a.extend((k, seq, dep * 2 + (1 if ipk is not None and r[ipk] == "1" else 0)))
            if seq > last[k]:
                last[k] = seq
                last_stop[k] = r[ist]
    # trains SNCF : la « direction » est un numéro de train → on met le nom du terminus
    names = {x[0]: x[1] for x in stops}
    for k, tid in enumerate(tids):
        h = trips[tid][3]
        if (not h or h.isdigit()) and last_stop[k] in names:
            trips[tid][3] = names[last_stop[k]][:80]
    # blocs par arrêt
    blocks, offs, pos = [], {}, 0
    nst = len(by_stop)
    for sid in list(by_stop):
        a = by_stop.pop(sid)
        lst = sorted(zip(a[0::3], a[1::3], a[2::3]), key=lambda x: x[2])
        tr, ti, st = [], {}, []
        for k, seq, dp in lst:
            if k not in ti:
                ti[k] = len(tr)
                tr.append(trips[tids[k]])
            st.append([ti[k], seq, dp >> 1, 1 if (dp & 1) or seq == last[k] else 0])
        b = gz({"tr": tr, "st": st})
        offs[sid] = (pos, len(b))
        pos += len(b)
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
            "with_times": nst, "trips": len(trips), "secs": round(time.time() - t0, 1)}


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
        json.dump({"fmt": FMT, "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "nets": index, "fails": fails}, f, ensure_ascii=False)
    print("terminé :", len(index), "réseaux,", len(fails), "échecs")


if __name__ == "__main__":
    main()
