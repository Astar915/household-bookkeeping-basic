"""Exercise the points calendar date marker against a region-local midnight."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is required for frontend regression checks")
class PointCalendarTodayTests(unittest.TestCase):
    def test_today_uses_region_clock_and_refreshes_across_midnight(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const app=fs.readFileSync('cloudflare-full/public/app.js','utf8');
const mobile=fs.readFileSync('cloudflare-full/public/mobile.js','utf8');
const dateSource=mobile.slice(mobile.indexOf('function dateAtTimeZone('),mobile.indexOf('const plainAmount'));
const clockSource=mobile.slice(mobile.indexOf('function pointCalendarCurrentDate('),mobile.indexOf('const sleepMobile ='));
const calendarSource=mobile.slice(mobile.indexOf('function pointCalendarMonthTitle('),mobile.indexOf('function pointCalendarPanelHtml('));
let now=Date.parse('2026-11-30T07:59:00Z'),clockTick;
class FixedDate extends Date {constructor(...args){super(...(args.length?args:[now]));}static now(){return now;}}
const ctx={Date:FixedDate,Intl,workspace:{date:'2026-11-20',preferences:{timeZone:'America/Los_Angeles'}},
 cachedBootstrap:{timeZone:'Asia/Tokyo'},currentUser:{id:'test'},selectedPage:'more',moreTab:'points',
 pointCalendarMonth:'2026-11',pointCalendarTodayKey:'',currentLanguage:'en-US',currentPointCalendarKey:()=>'',
 window:{setInterval(fn){clockTick=fn;}},document:{addEventListener(){}},
 refreshes:0,renderModule(){},cacheSet:async()=>{},
 e:value=>String(value),m:(zh,_ja,en)=>en,money:value=>String(value)};
ctx.loadWorkspace=()=>{ctx.refreshes++;return Promise.resolve();};
vm.createContext(ctx);vm.runInContext(dateSource+clockSource+calendarSource,ctx);
assert.equal(ctx.pointCalendarCurrentDate(),'2026-11-29'); // UTC is already Nov 30; the ledger region is still Nov 29.
const data={months:[{start_date:'2026-11-01',end_date:'2026-11-30',days:{
 '2026-11-29':{earned_minor:'12',pending_minor:'8'},'2026-11-30':{earned_minor:'4',pending_minor:'0'}}}]};
const month={year:2026,month:11,start_date:'2026-11-01',end_date:'2026-11-30'};
let html=ctx.pointCalendarMonthHtml({date:'2026-11-20'},null,data,month);
assert.equal((html.match(/aria-current="date"/g)||[]).length,1,html);
assert.match(html,/data-id="2026-11-29" aria-label="2026-11-29" aria-current="date"/);
assert.match(html,/point-calendar-earned/);assert.match(html,/point-calendar-pending/);
assert.match(html,/point-calendar-day blank" aria-hidden="true"/);
assert(!html.includes('class="point-calendar-day blank" aria-current'));
assert.equal(ctx.pointCalendarTodayKey,'2026-11-29');

// At 08:00 UTC Los Angeles reaches Nov 30. The live page checks the clock and
// asks the calendar to reload rather than relying on the old workspace date.
now=Date.parse('2026-11-30T08:01:00Z');clockTick();
assert.equal(ctx.pointCalendarCurrentDate(),'2026-11-30');
assert.equal(ctx.refreshes,1,JSON.stringify({now,today:ctx.pointCalendarCurrentDate(),key:ctx.pointCalendarTodayKey,page:ctx.selectedPage,tab:ctx.moreTab,tick:typeof clockTick}));assert.equal(ctx.pointCalendarTodayKey,'2026-11-30');
html=ctx.pointCalendarMonthHtml({date:'2026-11-20'},null,data,month);
assert.match(html,/data-id="2026-11-30" aria-label="2026-11-30" aria-current="date"/);
const css=fs.readFileSync('cloudflare-full/public/mobile.css','utf8');
assert.match(css,/\.point-calendar-day\.today\{outline:2px solid var\(--accent\);outline-offset:-2px\}/);
const index=fs.readFileSync('cloudflare-full/public/index.html','utf8');
const worker=fs.readFileSync('cloudflare-full/public/sw.js','utf8');
const assetVersion=index.match(/app\.js\?v=(\d+)/)?.[1];
assert(assetVersion&&index.includes(`mobile.js?v=${assetVersion}`));
assert(worker.includes(`mobile-v${assetVersion}`)&&worker.includes(`path + "?v=${assetVersion}"`));
'''
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            cwd=Path(__file__).resolve().parents[3],
            capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
