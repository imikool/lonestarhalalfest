#!/usr/bin/env python3
"""Reconcile only the public InstaFoods directory and its exact catalog cache."""
from __future__ import annotations

import argparse
import collections
import copy
import datetime as dt
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

SOURCE_URL = "https://instafoods.us/api/foods/catalog/public"
MARKER = "<!-- ================= FOOD VENDORS ON INSTAFOODS ================= -->"
STATUS_PATH = "data/instafoods-sync-status.json"
CACHE_PATH = "data/instafoods-catalog.json"
HISTORY_PATH = "data/instafoods-sync-log.json"
STORE_ID = re.compile(r"^catalog_store_[a-z0-9]+$")
ITEM_ID = re.compile(r"^catalog_item_[a-z0-9]+$")


def now_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def read_json(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def write_atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def validate(data):
    if not isinstance(data, dict) or data.get("apiVersion") != 1 or data.get("readOnly") is not True:
        raise ValueError("Unexpected public catalog schema or read-only contract")
    stores = data.get("stores")
    if not isinstance(stores, list) or not stores:
        raise ValueError("The source must contain a nonempty complete stores array")
    ids, items = set(), set()
    counts = collections.Counter()
    for store in stores:
        sid = store.get("id", "")
        if not isinstance(sid, str) or not STORE_ID.fullmatch(sid) or sid in ids:
            raise ValueError("Invalid or duplicate store ID")
        ids.add(sid)
        if not isinstance(store.get("name"), str) or not store["name"].strip():
            raise ValueError("A source store has no name")
        if store.get("type") not in ("restaurant", "home_chef"):
            raise ValueError("Unexpected source store type")
        if not isinstance(store.get("orderingEnabled"), bool) or not isinstance(store.get("status"), str):
            raise ValueError("Missing public ordering gates")
        if store["status"] == "setup_pending" and store["orderingEnabled"]:
            raise ValueError("A setup-pending source store cannot have ordering enabled")
        if not isinstance(store.get("menu"), list):
            raise ValueError("Missing source menu")
        for field in ("logoImage", "bannerImage"):
            image = store.get(field)
            if image is not None and (not isinstance(image, str) or not image.startswith("https://")):
                raise ValueError("Invalid public store image URL")
        counts["stores"] += 1
        counts["restaurants" if store["type"] == "restaurant" else "homeChefs"] += 1
        counts["logos"] += bool(store.get("logoImage"))
        counts["covers"] += bool(store.get("bannerImage"))
        counts["setupPending"] += store["status"] == "setup_pending"
        for item in store["menu"]:
            iid = item.get("id", "")
            if not isinstance(iid, str) or not ITEM_ID.fullmatch(iid) or iid in items:
                raise ValueError("Invalid or duplicate menu item ID")
            items.add(iid)
            if not isinstance(item.get("name"), str) or not item["name"].strip():
                raise ValueError("A source menu item has no name")
            price = item.get("priceMinor")
            # Null means the public source has no confirmed price; preserve it exactly.
            if price is not None and (isinstance(price, bool) or not isinstance(price, int) or price < 0):
                raise ValueError("Invalid priceMinor in source menu")
            if not isinstance(item.get("modifierGroups"), list):
                raise ValueError("Missing source modifier groups")
            for field in ("image",):
                image = item.get(field)
                if image is not None and (not isinstance(image, str) or not image.startswith("https://")):
                    raise ValueError("Invalid public item image URL")
            counts["menuItems"] += 1
            counts["itemPhotos"] += bool(item.get("image"))
    result = {key: int(counts[key]) for key in (
        "stores", "restaurants", "homeChefs", "menuItems", "itemPhotos", "logos", "covers", "setupPending"
    )}
    if any(data.get("counts", {}).get(key) != value for key, value in result.items()):
        raise ValueError("Source counts do not reconcile to the complete catalog")
    if not isinstance(data.get("revision"), str) or not data["revision"]:
        raise ValueError("Missing source revision")
    return result


def public_digest(data):
    # generatedAt is a request timestamp; it must not manufacture product changes.
    stable = {key: value for key, value in data.items() if key != "generatedAt"}
    return hashlib.sha256(canonical(stable).encode()).hexdigest()


def fetch_source(config):
    if config.get("sourceUrl") != SOURCE_URL:
        raise ValueError("Only the configured canonical public InstaFoods feed is allowed")
    attempts = int(config.get("attempts", 3))
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(SOURCE_URL, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=30) as response:
                if response.status != 200:
                    raise ValueError("Source did not return HTTP200")
                body = response.read(12_000_001)
            if len(body) > 12_000_000:
                raise ValueError("Source exceeds the supported public-catalog size")
            data = json.loads(body)
            validate(data)
            return data, attempt
        except urllib.error.HTTPError as error:
            # Authentication, denial and challenges are terminal. No alternate host or headers.
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt == attempts:
                failure = RuntimeError(f"Canonical public feed HTTP{error.code}")
                body = error.read(2048)
                failure.diagnostics = {
                    "status": error.code, "method": "GET", "url": SOURCE_URL,
                    "responseHeaders": {key.lower(): value for key, value in error.headers.items()
                                        if key.lower() in ("server", "content-type", "cf-ray", "via", "x-request-id", "x-mitmproxy-blocked-reason")},
                    "responseBodySha256": hashlib.sha256(body).hexdigest(),
                    "responseExcerpt": re.sub(r"<[^>]+>", " ", body.decode("utf-8", "replace"))[:600],
                }
                raise failure from error
        except (urllib.error.URLError, TimeoutError):
            if attempt == attempts:
                raise RuntimeError("Canonical public feed could not be reached")
        time.sleep((5, 15)[min(attempt - 1, 1)])
    raise RuntimeError("Canonical public feed unavailable")


def fetch_stable_source(config):
    data, attempts = fetch_source(config)
    for _ in range(3):
        verification, current_attempts = fetch_source(config)
        attempts += current_attempts
        if public_digest(data) == public_digest(verification):
            return verification, attempts
        data = verification
    raise RuntimeError("Canonical revision kept changing; retaining the prior complete snapshot")


def region(text):
    if text.count(MARKER) != 1:
        raise ValueError("Food Vendors marker missing or duplicated; preserving existing page")
    start = text.index(MARKER)
    end = text.find("</section>", start)
    if end < 0 or 'id="food-vendors"' not in text[start:end]:
        raise ValueError("Food Vendors section could not be safely bounded")
    return start, end + len("</section>")


def outside_digest(text):
    start, end = region(text)
    return hashlib.sha256((text[:start] + text[end:]).encode()).hexdigest()


def source_ids(data):
    if not data:
        return set(), set()
    return ({s["id"] for s in data["stores"]}, {i["id"] for s in data["stores"] for i in s["menu"]})


def reconcile_delta(previous, latest, existing_html):
    new_stores, new_items = source_ids(latest)
    if previous:
        old_stores, old_items = source_ids(previous)
        before = previous["counts"]
    else:
        start, end = region(existing_html)
        old_stores = set(re.findall(r"catalog_store_[a-z0-9]+", existing_html[start:end]))
        old_items = set()
        match = re.search(r"<strong>([\d,]+)</strong> menu items", existing_html[start:end])
        before = {"stores": len(old_stores), "menuItems": int(match[1].replace(",", "")) if match else None, "itemPhotos": None}
    return {
        "before": before, "after": latest["counts"],
        "storesAdded": sorted(new_stores - old_stores), "storesRemoved": sorted(old_stores - new_stores),
        "itemsAdded": sorted(new_items - old_items) if previous else [],
        "itemsRemoved": sorted(old_items - new_items) if previous else [],
        "initialItemDeltaUnavailable": previous is None,
    }


# Only the visitor browser reads the feed. The verified HTML remains the fallback.
BROWSER_REFRESH = r'''<script>
(function () {
  'use strict';
  const root=document.getElementById('food-vendors'), grid=root.querySelector('#fvGrid');
  const note=root.querySelector('.fv-note'), stamp=note.querySelector('time');
  const stats=root.querySelectorAll('.fv-stat strong'), input=root.querySelector('#fvSearchInput');
  const info=document.createElement('span');
  note.append(info);
  const hour=3600000;
  let busy=false, timer, due=0, failures=0, lastGood=0, dynamic=false, blocked=false;
  const checked=value=>{if(!value)throw Error('Incomplete public catalog')};
  const label=v=>typeof v==='string'&&v.trim();
  function validate(d){
    checked(d.apiVersion===1&&d.readOnly===true&&d.dataSource==='live_shared_catalog'&&label(d.revision));
    checked(Array.isArray(d.stores)&&d.stores.length&&d.counts);
    const ids=new Set(),items=new Set(),branches=new Set();
    const counts={stores:0,restaurants:0,homeChefs:0,menuItems:0,itemPhotos:0,logos:0,covers:0,setupPending:0};
    for(const s of d.stores){
      checked(/^catalog_store_[a-zA-Z0-9_-]+$/.test(s.id)&&!ids.has(s.id)&&label(s.name));
      checked(['restaurant','home_chef'].includes(s.type)&&Array.isArray(s.menu)&&/^[A-Z]{2}$/.test(s.country));
      checked(typeof s.orderingEnabled==='boolean'&&label(s.status)&&!(s.status==='setup_pending'&&s.orderingEnabled));
      ids.add(s.id); counts.stores++; counts[s.type==='restaurant'?'restaurants':'homeChefs']++;
      if(s.logoImage)counts.logos++;if(s.bannerImage)counts.covers++;if(s.status==='setup_pending')counts.setupPending++;
      if(/^Crypto Burger\b/i.test(s.name)){
        const key=s.name.toLowerCase().replace(/[^a-z0-9]/g,'');
        checked(!branches.has(key)&&branches.size<3);branches.add(key);
      }
      for(const i of s.menu){
        checked(/^catalog_item_[a-zA-Z0-9_-]+$/.test(i.id)&&!items.has(i.id)&&label(i.name));
        checked(i.priceMinor===null||Number.isSafeInteger(i.priceMinor));
        items.add(i.id);counts.menuItems++;if(i.image)counts.itemPhotos++;
      }
    }
    checked(counts.menuItems>0&&Object.keys(counts).every(k=>counts[k]===d.counts[k]));
    return counts;
  }
  function add(parent,tag,cls,text){
    const el=document.createElement(tag);if(cls)el.className=cls;
    if(text!==undefined)el.textContent=text;parent.append(el);return el;
  }
  function card(fragment,s){
    const pending=s.status==='setup_pending', type=s.type==='home_chef'?'Home chef':'Restaurant';
    const cuisine=type+(s.cuisine?' · '+s.cuisine:'');
    const article=add(fragment,'article','fv-card');
    Object.assign(article.dataset,{storeId:s.id,fvType:s.type,sourceStatus:s.status,orderingEnabled:String(s.orderingEnabled),
      fvSearch:[s.name,cuisine,...s.menu.map(i=>i.name+' '+(i.category||''))].join(' ').toLowerCase()});
    const top=add(article,'div','fv-card-top'),logo=add(top,'span','fv-logo');
    if(/^https:\/\/(?:instafoods\.us|instafoods-wjeuyxvz\.manus\.space)\/api\/foods\/catalog\/public-image\?key=public(?:%2F|\/)[a-f0-9]{64}_[\w-]+\.(?:webp|jpe?g|png|gif|avif)$/i.test(s.logoImage)){
      const img=add(logo,'img');img.width=80;img.height=80;img.alt=s.name+' logo';img.loading='lazy';img.decoding='async';
      img.onerror=()=>{logo.textContent=s.name[0]};img.src=s.logoImage;
    }else logo.textContent=s.name[0];
    add(top,'h3','',s.name);add(article,'p','fv-cuisine',cuisine);
    const meta=add(article,'div','fv-meta');
    add(meta,'span','fv-items',s.menu.length.toLocaleString('en-US')+' menu items');
    add(meta,'span','fv-status',pending?'Ordering setup pending':s.orderingEnabled?'Ordering available':'Ordering unavailable');
    const actions=add(article,'div','fv-actions');
    function link(cls,path,text){
      const a=add(actions,'a',cls,text);a.href='https://instafoods.us/foods/'+path;
      a.target='_blank';a.rel='noopener';a.setAttribute('aria-label',text+' for '+s.name+' on InstaFoods (opens in a new tab)');
    }
    link('fv-view','stores/'+s.id+'?country='+s.country,'View menu');
    if(pending)link('fv-claim','claim/'+s.id,'Claim this store');
  }
  // The original filter keeps references to the embedded cards. Once replaced,
  // apply the current selection to the new list after its handlers run.
  function apply(){
    if(!dynamic)return;
    const q=input.value.trim().toLowerCase(),type=root.querySelector('[data-fv-filter][aria-pressed=true]')?.dataset.fvFilter||'all';
    let shown=0;
    for(const c of grid.children){
      c.hidden=!(type==='all'||c.dataset.fvType===type)||!c.dataset.fvSearch.includes(q);
      if(!c.hidden)shown++;
    }
    const total=grid.childElementCount;
    root.querySelector('#fvCount').textContent=(shown===total?'Showing all '+total:'Showing '+shown+' of '+total)+' food vendors';
    root.querySelector('#fvEmpty').classList.toggle('show',shown===0);
  }
  root.addEventListener('input',apply);
  root.addEventListener('click',e=>{if(e.target.closest('[data-fv-filter]'))apply()});
  async function refresh(){
    if(busy||blocked)return;
    busy=true;clearTimeout(timer);
    const abort=new AbortController(),stop=setTimeout(()=>abort.abort(),25000);
    try{
      const res=await fetch('https://instafoods.us/api/foods/catalog/public',{credentials:'omit',cache:'no-store',redirect:'error',signal:abort.signal});
      if(res.status===401||res.status===403){
        blocked=true;
        info.textContent=lastGood?' Live updates are unavailable for this visit. Showing the last verified list.':' Live updates are unavailable for this visit. Showing the saved catalog.';
        root.dataset.refreshState='blocked';
        return;
      }
      checked(res.ok);const d=await res.json(),counts=validate(d);
      if(root.dataset.catalogRevision!==d.revision){
        const fragment=document.createDocumentFragment();
        for(const s of d.stores)card(fragment,s);
        grid.replaceChildren(fragment);
        ['stores','restaurants','homeChefs','menuItems'].forEach((k,i)=>stats[i].textContent=counts[k].toLocaleString('en-US'));
        root.dataset.catalogRevision=d.revision;root.dataset.itemPhotos=counts.itemPhotos;
        dynamic=true;apply();
      }
      lastGood=Date.now();failures=0;
      const iso=new Date(lastGood).toISOString();
      stamp.dateTime=iso;stamp.textContent=iso.slice(0,19).replace('T',' ')+' UTC';
      info.textContent=' Checked on each visit and hourly while open.';
      root.dataset.refreshState='live';
    }catch{
      failures++;
      info.textContent=lastGood?' Live refresh unavailable. Showing the last verified list.':' Live refresh unavailable. Showing the saved catalog.';
      root.dataset.refreshState=lastGood?'retained':'snapshot';
    }finally{
      clearTimeout(stop);busy=false;
      if(blocked){
        due=0;delete root.dataset.nextRefresh;
      }else{
        const delay=failures?Math.min(hour,60000*2**Math.min(failures-1,6)):hour-Date.now()%hour;
        due=Date.now()+delay;root.dataset.nextRefresh=new Date(due).toISOString();timer=setTimeout(refresh,delay);
      }
    }
  }
  window.addEventListener('pageshow',e=>{if(e.persisted)refresh()});
  window.addEventListener('online',()=>{if(failures)refresh()});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden&&Date.now()>=due)refresh()});
  refresh();
})();
</script>
'''

def render_directory(data, checked_at):
    esc = lambda value: html.escape(str(value), quote=True)
    counts = data["counts"]
    cards = []
    for store in data["stores"]:
        sid, name = store["id"], store["name"]
        label = "Home chef" if store["type"] == "home_chef" else "Restaurant"
        cuisine = label + (" · " + store["cuisine"] if store.get("cuisine") else "")
        terms = " ".join([name, cuisine] + [i["name"] + " " + str(i.get("category", "")) for i in store["menu"]]).lower()
        logo = (f'<img src="{esc(store["logoImage"])}" alt="{esc(name)} logo" width="80" height="80" loading="lazy" decoding="async" />'
                if store.get("logoImage") else f'<span aria-hidden="true">{esc(name[:1])}</span>')
        pending = store["status"] == "setup_pending"
        status = "Ordering setup pending" if pending else ("Ordering available" if store["orderingEnabled"] else "Ordering unavailable")
        claim = (f'<a class="fv-claim" href="https://instafoods.us/foods/claim/{sid}" target="_blank" rel="noopener" aria-label="Claim this store: {esc(name)} on InstaFoods (opens in a new tab)">Claim this store</a>' if pending else "")
        cards.append(f'''            <article class="fv-card" data-store-id="{sid}" data-fv-type="{esc(store['type'])}" data-fv-search="{esc(terms)}" data-source-status="{esc(store['status'])}" data-ordering-enabled="{str(store['orderingEnabled']).lower()}">
              <div class="fv-card-top"><span class="fv-logo">{logo}</span><h3>{esc(name)}</h3></div>
              <p class="fv-cuisine">{esc(cuisine)}</p>
              <div class="fv-meta"><span class="fv-items">{len(store['menu']):,} menu items</span><span class="fv-status">{status}</span></div>
              <div class="fv-actions"><a class="fv-view" href="https://instafoods.us/foods/stores/{sid}?country={esc(store['country'])}" target="_blank" rel="noopener" aria-label="View {esc(name)} menu on InstaFoods (opens in a new tab)">View menu</a>{claim}</div>
            </article>''')
    return f'''{MARKER}
    <section class="section food-vendors-band" id="food-vendors" aria-labelledby="foodVendorsTitle" data-catalog-revision="{esc(data['revision'])}" data-item-photos="{counts['itemPhotos']}">
      <div class="wrap">
        <div class="section-head">
          <h2 id="foodVendorsTitle">Food Vendors on InstaFoods</h2>
          <p class="lede">Every restaurant and home chef in the public InstaFoods catalog. Search by restaurant, cuisine or food, view the full menu, or claim your store on InstaFoods. Ordering opens once a store is claimed, verified and activated.</p>
        </div>
        <div class="fv-stats" aria-label="InstaFoods catalog totals">
          <span class="fv-stat"><strong>{counts['stores']:,}</strong> food vendors</span>
          <span class="fv-stat"><strong>{counts['restaurants']:,}</strong> restaurants</span>
          <span class="fv-stat"><strong>{counts['homeChefs']:,}</strong> home chefs</span>
          <span class="fv-stat"><strong>{counts['menuItems']:,}</strong> menu items</span>
          <span class="fv-stat"><strong>0%</strong> commission</span>
          <span class="fv-stat"><strong>$4.99</strong> US customer service fee</span>
        </div>
        <div class="fv-tools">
          <div class="fv-search"><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.8"/><path d="m16 16 5 5"/></svg><label class="visually-hidden" for="fvSearchInput">Search restaurants, cuisine or food</label><input type="search" id="fvSearchInput" placeholder="Search restaurants or food" autocomplete="off" /></div>
          <div class="fv-filters" role="group" aria-label="Filter food vendors"><button type="button" class="fv-filter" data-fv-filter="all" aria-pressed="true">All vendors</button><button type="button" class="fv-filter" data-fv-filter="restaurant" aria-pressed="false">Restaurants</button><button type="button" class="fv-filter" data-fv-filter="home_chef" aria-pressed="false">Home chefs</button></div>
        </div>
        <p class="fv-count" id="fvCount" role="status">Showing all {counts['stores']:,} food vendors</p>
        <div class="fv-grid" id="fvGrid">
{chr(10).join(cards)}
        </div>
        <div class="fv-empty" id="fvEmpty"><p><strong>No vendor matches that search.</strong><br />Try another restaurant, cuisine or food.</p><p><a class="btn btn-gold btn-sm" href="https://instafoods.us" target="_blank" rel="noopener">Open InstaFoods</a></p></div>
        <div class="fv-cta"><h3>See them all live on <span class="gold">InstaFoods</span></h3><p>View complete menus with current names, prices and product photos. Free setup, 0% commission and a flat $4.99 US customer service fee. Ordering stays unavailable until the store is claimed, verified and activated.</p><div class="fv-cta-btns"><a class="btn btn-gold" href="https://instafoods.us" target="_blank" rel="noopener">View all food vendors</a><a class="btn btn-outline" href="https://instafoods.us/foods/vendors" target="_blank" rel="noopener">Find &amp; claim your store</a></div></div>
        <p class="fv-note">Catalog checked <time datetime="{esc(checked_at)}">{esc(checked_at.replace('T', ' ').replace('Z', ' UTC'))}</time>. Menu links open the current InstaFoods listing.</p>
        {BROWSER_REFRESH}
      </div>
    </section>'''


def apply_snapshot(root, data, checked_at):
    counts = validate(data)
    page = root / "index.html"
    original = page.read_text()
    previous = read_json(root / CACHE_PATH)
    if previous:
        validate(previous)
    delta = reconcile_delta(previous, data, original)
    same = previous is not None and public_digest(previous) == public_digest(data)
    start, end = region(original)
    rendered_at = checked_at
    if same:
        # Template-only releases retain the snapshot's existing displayed timestamp.
        prior_time = re.search(r'<time datetime="([^"]+)"', original[start:end])
        if prior_time:
            rendered_at = prior_time.group(1)
    updated = original[:start] + render_directory(data, rendered_at) + original[end:]
    section_changed = updated != original
    if outside_digest(original) != outside_digest(updated):
        raise ValueError("Changes escaped the Food Vendors section")
    if section_changed:
        page.write_text(updated)
    if not same:
        write_atomic(root / CACHE_PATH, data)  # Preserve every public field and menu record.
    return {"changed": not same or section_changed, "counts": counts, "delta": delta,
            "sourceRevision": data["revision"], "sourceGeneratedAt": data["generatedAt"],
            "contentSha256": public_digest(data), "outsideFoodVendorsSha256": outside_digest(original)}


def next_run(timestamp, enabled):
    if not enabled:
        return None
    value = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    candidate = value.replace(minute=17, second=0, microsecond=0)
    if candidate <= value:
        candidate += dt.timedelta(hours=1)
    return candidate.isoformat().replace("+00:00", "Z")


def run(root, fixture=None):
    config = read_json(root / "food-vendors-sync.json")
    if not config or config.get("sourceUrl") != SOURCE_URL:
        raise ValueError("Missing or invalid canonical-source configuration")
    checked = now_utc()
    previous_status = read_json(root / STATUS_PATH, {})
    enabled = config.get("enabled") is True
    status = {**previous_status, "schemaVersion": 1, "sourceUrl": SOURCE_URL,
              "enabled": enabled, "schedule": "17 * * * *", "timezone": "Etc/UTC",
              "hourlySourceState": config.get("hourlySourceState", "enabled" if enabled else "paused"),
              "hourlyError": config.get("pausedReason") if not enabled else None,
              "lastAttemptAt": checked, "nextExpectedRunAt": next_run(checked, enabled),
              "statusUrl": "https://lonestarhalalfest.com/" + STATUS_PATH,
              "logUrl": "https://lonestarhalalfest.com/" + HISTORY_PATH}
    if os.environ.get("GITHUB_RUN_ID"):
        status["lastRunUrl"] = "https://github.com/imikool/lonestarhalalfest/actions/runs/" + os.environ["GITHUB_RUN_ID"]
    exit_code = 0
    if not enabled and not fixture:
        blocked = config.get("hourlySourceState") == "blocked"
        status.update(lastResult="blocked" if blocked else "paused", changed=False,
                      error=config.get("pausedReason") if blocked else None)
        exit_code = 1 if blocked else 0
    else:
        try:
            if fixture:
                data, attempts = json.loads(fixture.read_text()), 0
            else:
                data, attempts = fetch_stable_source(config)
            result = apply_snapshot(root, data, checked)
            status.update(result,
                          lastResult=("snapshot_updated" if result["changed"] else "snapshot_unchanged") if fixture else ("updated" if result["changed"] else "unchanged"),
                          lastSuccessfulAppliedAt=checked, lastAppliedSourceRevision=data["revision"],
                          error=None, attempts=attempts,
                          sourceMode="explicit_verified_snapshot" if fixture else "canonical_http")
            if fixture:
                status["lastSnapshotAppliedAt"] = checked
            else:
                status.update(lastSuccessAt=checked, lastCanonicalSuccessAt=checked,
                              hourlySourceState="operational", hourlyError=None,
                              sourceErrorDiagnostics=None)
        except Exception as error:
            status.update(lastResult="failed", changed=False, error=str(error)[:240],
                          sourceErrorDiagnostics=getattr(error, "diagnostics", None))
            exit_code = 1
    write_atomic(root / STATUS_PATH, status)
    history = read_json(root / HISTORY_PATH, [])
    compact = {key: status.get(key) for key in (
        "lastAttemptAt", "lastSuccessAt", "lastResult", "sourceRevision", "counts", "changed",
        "sourceMode", "error", "lastRunUrl"
    )}
    if status.get("delta"):
        compact["changes"] = {key: len(status["delta"].get(key, [])) for key in ("storesAdded", "storesRemoved", "itemsAdded", "itemsRemoved")}
    history.append(compact)
    write_atomic(root / HISTORY_PATH, history[-168:])
    print(json.dumps({key: status.get(key) for key in ("lastResult", "counts", "sourceRevision", "changed", "error", "lastSuccessAt")}))
    return exit_code


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--snapshot", type=Path, help="Explicitly supplied public snapshot; never used by recurring runs")
    args = parser.parse_args()
    sys.exit(run(args.root, args.snapshot))

