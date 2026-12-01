import asyncio
import base64
import functools
import http.server
import json
import os
import struct
import threading
from playwright.async_api import async_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..'))
GAME = 'file://' + os.path.join(ROOT, 'index.html')
OUT = os.path.join(HERE, 'out')
os.makedirs(OUT, exist_ok=True)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def start_http_server():
    handler = functools.partial(QuietHandler, directory=ROOT)
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, port


def read_png_size(path):
    with open(path, 'rb') as f:
        hdr = f.read(24)
    assert hdr[:8] == b'\x89PNG\r\n\x1a\n', f'Invalid PNG signature: {hdr[:8]!r}'
    return struct.unpack('>II', hdr[16:24])


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            executable_path=os.environ.get('CHROME') or None,
            args=['--no-sandbox', '--autoplay-policy=no-user-gesture-required'],
        )
        context = await browser.new_context(
            viewport={'width': 390, 'height': 844},
            device_scale_factor=2,
            accept_downloads=True,
        )
        await context.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, content_type='text/css', body=''))
        await context.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))
        pg = await context.new_page()
        errs = []
        pg.on('pageerror', lambda e: errs.append(f'pageerror: {e}'))
        pg.on('console', lambda m: errs.append(f'console.error: {m.text}') if m.type == 'error' else None)

        # ------------------------------------------------------------------
        # 0. Load on file:// — check zero TDZ/SW errors & deduplicated <head>
        # ------------------------------------------------------------------
        await pg.goto(GAME + '?dev')
        await pg.wait_for_timeout(400)
        assert not errs, f'Startup errors on file://: {errs}'

        head_info = await pg.evaluate("""() => ({
            desc: document.querySelectorAll('head meta[name="description"]').length,
            appleCap: document.querySelectorAll('head meta[name="apple-mobile-web-app-capable"]').length,
            icons: document.querySelectorAll('head link[rel="icon"]').length,
            manifest: document.querySelector('head link[rel="manifest"]')?.getAttribute('href') || null,
            wide: document.body.classList.contains('wide'),
            W, H
        })""")
        assert head_info['desc'] == 1, f'Expected 1 description meta, got {head_info}'
        assert head_info['appleCap'] == 1, f'Expected 1 apple-mobile-web-app-capable, got {head_info}'
        assert head_info['icons'] == 1, f'Expected 1 icon link, got {head_info}'
        assert head_info['manifest'] == 'manifest.json', f'Missing manifest link: {head_info}'
        assert not head_info['wide'] and head_info['W'] == 390, f'Phone layout broken: {head_info}'
        print('[PASS] 0 & 4a: file:// startup (no TDZ/SW error) & <head> dedup')

        # Validate manifest.json content
        with open(os.path.join(ROOT, 'manifest.json'), 'r', encoding='utf-8') as f:
            mf = json.load(f)
        assert mf['display'] == 'standalone', mf
        assert mf['orientation'] == 'portrait', mf
        srcs = {ic['src'] for ic in mf['icons']}
        assert {'icon.png', 'icon-512.png'}.issubset(srcs), f'Missing icons in manifest: {srcs}'
        print('[PASS] 4b: manifest.json validated')

        # ------------------------------------------------------------------
        # 1. Independent audio buses (sfxBus vs MUS.bus) & rain toggle
        # ------------------------------------------------------------------
        rain_day = await pg.evaluate("""() => {
            for (let d = 1; d <= 50; d++) {
                SAVE.day = d;
                if (cfg().special === 'rain') return d;
            }
            return -1;
        }""")
        assert rain_day > 0, 'Could not find a rainy day'
        await pg.evaluate(f"""() => {{
            devState({rain_day});
            SET.music = true; SET.sfx = true; MUS.on = true; saveSet();
            initAudio();
            startPlay();
        }}""")
        await pg.wait_for_timeout(200)

        a1 = await pg.evaluate("""() => ({
            hasAC: !!AC,
            masterGain: master ? master.gain.value : -1,
            sfxGain: sfxBus ? sfxBus.gain.value : -1,
            musStarted: MUS.started,
            hasMusBus: !!MUS.bus,
            hasRain: !!RAIN
        })""")
        assert a1['hasAC'] and a1['masterGain'] > 0.5 and a1['sfxGain'] == 1, f'Initial audio bad: {a1}'
        assert a1['musStarted'] and a1['hasMusBus'] and a1['hasRain'], f'Music/rain not started: {a1}'

        # Open menu and toggle SFX OFF -> master stays audible, MUS stays started, RAIN stops
        await pg.click('#setBtn')
        await pg.wait_for_timeout(120)
        await pg.click('#sSfx')
        await pg.wait_for_timeout(100)
        a2 = await pg.evaluate("""() => ({
            sfx: SET.sfx,
            masterGain: master.gain.value,
            sfxGain: sfxBus.gain.value,
            musStarted: MUS.started,
            hasRain: !!RAIN
        })""")
        assert a2['sfx'] is False and a2['sfxGain'] == 0, f'SFX not muted: {a2}'
        assert a2['masterGain'] > 0.5 and a2['musStarted'], f'Music was muted with SFX!: {a2}'
        assert a2['hasRain'] is False, f'Rain did not stop when SFX muted: {a2}'

        # Toggle SFX back ON -> sfxBus=1 and rain restarts
        await pg.click('#sSfx')
        await pg.wait_for_timeout(100)
        a3 = await pg.evaluate("() => ({ sfx: SET.sfx, sfxGain: sfxBus.gain.value, hasRain: !!RAIN })")
        assert a3['sfx'] is True and a3['sfxGain'] == 1 and a3['hasRain'] is True, f'SFX/rain failed to restore: {a3}'

        # Toggle Music OFF -> MUS stops while sfxBus stays 1
        await pg.click('#sMusic')
        await pg.wait_for_timeout(100)
        a4 = await pg.evaluate("() => ({ music: SET.music, musStarted: MUS.started, sfxGain: sfxBus.gain.value })")
        assert a4['music'] is False and a4['musStarted'] is False and a4['sfxGain'] == 1, f'Music toggle affected SFX: {a4}'
        # Re-enable music and close menu
        await pg.click('#sMusic')
        await pg.click('#setBtn')
        await pg.wait_for_timeout(100)
        print('[PASS] 1: Independent sfxBus / MUS.bus & rain toggle')

        # ------------------------------------------------------------------
        # 2. Chord-synced SND.pay / SND.clink restored (no duplicate overrides)
        # ------------------------------------------------------------------
        snd_info = await pg.evaluate("""() => {
            G.combo = 0; SND.pay(); SND.clink(); SND.stop(); SND.grind();
            G.combo = 5; SND.pay(); SND.clink();
            return {
                pay: SND.pay.toString(),
                clink: SND.clink.toString(),
                stop: SND.stop.toString(),
                grind: SND.grind.toString()
            };
        }""")
        assert 'mallet' in snd_info['pay'] and 'noteAt' in snd_info['pay'] and 'combo' in snd_info['pay'], snd_info['pay']
        assert 'mallet' in snd_info['clink'] and 'noteAt' in snd_info['clink'], snd_info['clink']
        with open(os.path.join(ROOT, 'index.html'), 'r', encoding='utf-8') as f:
            html_src = f.read()
        for sym in ('SND.pay=', 'SND.clink=', 'SND.stop=', 'SND.grind='):
            assert sym not in html_src, f'Found duplicate override {sym} in index.html'
        print('[PASS] 2: Chord-synced SND.pay / SND.clink restored & duplicate overrides cleaned')

        # ------------------------------------------------------------------
        # 3. Pause freezes G.t / G.sceneT / QUAL FPS & redraws only once (+ on resize)
        # ------------------------------------------------------------------
        await pg.evaluate("""() => {
            window.__drawCount = 0;
            const origDraw = Scenes.play.draw;
            Scenes.play.draw = function() { window.__drawCount++; return origDraw.apply(this, arguments); };
        }""")
        await pg.wait_for_timeout(150)
        # Open menu -> enter pause
        await pg.click('#setBtn')
        await pg.wait_for_timeout(120)
        p0 = await pg.evaluate("""() => ({
            paused: G.paused, t: G.t, sceneT: G.sceneT,
            acc: QUAL.acc, n: QUAL.n, draws: window.__drawCount
        })""")
        assert p0['paused'] is True, f'Not paused: {p0}'

        await pg.wait_for_timeout(450)
        p1 = await pg.evaluate("""() => ({
            paused: G.paused, t: G.t, sceneT: G.sceneT,
            acc: QUAL.acc, n: QUAL.n, draws: window.__drawCount
        })""")
        assert p1['t'] == p0['t'] and p1['sceneT'] == p0['sceneT'], f'Timers advanced while paused: {p0} -> {p1}'
        assert p1['acc'] == p0['acc'] and p1['n'] == p0['n'], f'FPS monitor ran while paused: {p0} -> {p1}'
        assert p1['draws'] == p0['draws'], f'Canvas kept redrawing while paused: {p0} -> {p1}'

        # Trigger resize while paused -> exactly 1 redraw, timers still frozen
        await pg.set_viewport_size({'width': 390, 'height': 800})
        await pg.wait_for_timeout(180)
        p2 = await pg.evaluate("""() => ({
            t: G.t, sceneT: G.sceneT, draws: window.__drawCount
        })""")
        assert p2['draws'] == p1['draws'] + 1, f'Expected 1 redraw on resize while paused: {p1} -> {p2}'
        assert p2['t'] == p0['t'] and p2['sceneT'] == p0['sceneT'], f'Timers moved on resize while paused: {p0} -> {p2}'

        # Restore viewport and unpause -> timers & drawing resume
        await pg.set_viewport_size({'width': 390, 'height': 844})
        await pg.click('#setBtn')
        await pg.wait_for_timeout(200)
        p3 = await pg.evaluate("() => ({ paused: G.paused, t: G.t, draws: window.__drawCount })")
        assert p3['paused'] is False and p3['t'] > p0['t'] and p3['draws'] > p2['draws'], f'Failed to resume: {p3}'
        print('[PASS] 3: Pause freezes timers/FPS monitor and redraws only on pause/resize')

        # ------------------------------------------------------------------
        # 5. Menu save code export / import (CAFE1: + UTF-8 Base64 JSON)
        # ------------------------------------------------------------------
        await pg.evaluate("""() => {
            devState(25, { money: 4321 });
            SAVE.wk = { w: 4, served: 42, perfects: 20, hearts: 5, lost: 1, money: 2500, best: 680, bestDay: '周三', cups: ['碎花杯'], staff: ['小龙'] };
            SAVE.photos = [{ w: 1, st: ['dragon'], ok: true }, { w: 2, st: ['dragon', 'snow'], ok: true }];
            save();
            go('open');
        }""")
        await pg.wait_for_timeout(150)
        await pg.click('#setBtn')
        await pg.wait_for_timeout(150)
        await pg.screenshot(path=os.path.join(OUT, 'v32_menu_save.png'))

        us = await pg.evaluate("getComputedStyle(document.getElementById('saveCode')).userSelect")
        assert us == 'text', f'#saveCode should be selectable (user-select: text), got {us}'

        await pg.click('#sExport')
        await pg.wait_for_timeout(100)
        exported = await pg.input_value('#saveCode')
        assert exported.startswith('CAFE1:'), f'Invalid save code prefix: {exported[:20]}'

        # Invalid code should be rejected without overwriting SAVE
        await pg.fill('#saveCode', 'INVALID_CODE')
        await pg.click('#sImport')
        await pg.wait_for_timeout(100)
        bad_check = await pg.evaluate("() => ({ day: SAVE.day, msg: document.getElementById('saveMsg').textContent })")
        assert bad_check['day'] == 25 and '无效' in bad_check['msg'], f'Invalid code handling broken: {bad_check}'

        # Reset to day 1, then import exported code
        await pg.evaluate("() => { SAVE = freshSave(); save(); }")
        assert await pg.evaluate("SAVE.day") == 1
        await pg.fill('#saveCode', exported)
        await pg.click('#sImport')
        await pg.wait_for_timeout(200)
        imp = await pg.evaluate("""() => ({
            day: SAVE.day,
            weekMoney: SAVE.weekMoney,
            bestDay: SAVE.wk && SAVE.wk.bestDay,
            cups: SAVE.wk && SAVE.wk.cups,
            photos: SAVE.photos.length,
            scene: G.scene,
            panelOpen: document.getElementById('setPanel').classList.contains('show')
        })""")
        assert imp['day'] == 25 and imp['weekMoney'] == 4321, f'Import mismatch: {imp}'
        assert imp['bestDay'] == '周三' and imp['cups'] == ['碎花杯'], f'UTF-8 mismatch: {imp}'
        assert imp['photos'] == 2 and imp['scene'] == 'open' and not imp['panelOpen'], f'Scene refresh mismatch: {imp}'

        # Partial save merges against DEFAULT_SAVE and strips unknown keys
        partial_code = 'CAFE1:' + base64.b64encode(json.dumps({'day': 12, 'weekMoney': 777, 'unknownField': 99}).encode('utf-8')).decode('ascii')
        await pg.click('#setBtn')
        await pg.fill('#saveCode', partial_code)
        await pg.click('#sImport')
        await pg.wait_for_timeout(150)
        merged = await pg.evaluate("""() => ({
            day: SAVE.day,
            weekMoney: SAVE.weekMoney,
            hasStaff: typeof SAVE.staff === 'object' && SAVE.staff !== null,
            hasUnknown: 'unknownField' in SAVE
        })""")
        assert merged == {'day': 12, 'weekMoney': 777, 'hasStaff': True, 'hasUnknown': False}, f'Merge mismatch: {merged}'
        print('[PASS] 5: Menu save export/import (CAFE1 UTF-8 Base64 + DEFAULT_SAVE validation)')

        # ------------------------------------------------------------------
        # 6. Widescreen (Mac/iPad) adaptation, button alignment, pointer mapping
        # ------------------------------------------------------------------
        await pg.evaluate("go('open')")
        await pg.wait_for_timeout(120)
        for label, vw, vh in [('mac', 1280, 800), ('ipad_land', 1024, 768), ('ipad_port', 768, 1024)]:
            await pg.set_viewport_size({'width': vw, 'height': vh})
            await pg.wait_for_timeout(180)
            geo = await pg.evaluate("""() => {
                const cvr = document.getElementById('c').getBoundingClientRect();
                const sbr = document.getElementById('setBtn').getBoundingClientRect();
                const dbr = document.getElementById('devBtn').getBoundingClientRect();
                return {
                    W, H, wide: document.body.classList.contains('wide'),
                    cv: { left: cvr.left, right: cvr.right, width: cvr.width },
                    setBtn: { left: sbr.left, right: sbr.right },
                    devBtn: { left: dbr.left, right: dbr.right }
                };
            }""")
            assert geo['wide'], f'{label}: expected body.wide'
            assert 390 <= geo['W'] <= 460, f'{label}: W out of 390-460 range: {geo}'
            assert abs((geo['cv']['left'] + geo['cv']['right']) / 2 - vw / 2) <= 2, f'{label}: canvas not centered: {geo}'
            assert geo['setBtn']['left'] >= geo['cv']['left'] and geo['setBtn']['right'] <= geo['cv']['right'] + 1, f'{label}: setBtn outside canvas: {geo}'
            assert geo['devBtn']['left'] >= geo['cv']['left'] - 1 and geo['devBtn']['right'] <= geo['cv']['right'], f'{label}: devBtn outside canvas: {geo}'
            if label == 'mac':
                await pg.screenshot(path=os.path.join(OUT, 'v32_widescreen_mac.png'))

        # Verify pointer coordinate conversion with real mouse click on centered canvas
        await pg.set_viewport_size({'width': 1280, 'height': 800})
        await pg.evaluate("() => { go('album'); Scenes.album.tab = 'cups'; }")
        await pg.wait_for_timeout(150)
        tab_click = await pg.evaluate("""() => {
            const cvr = document.getElementById('c').getBoundingClientRect();
            const t = Scenes.album.tb.find(x => x.k === 'photos');
            return { x: cvr.left + t.x + t.w / 2, y: cvr.top + t.y + t.h / 2 };
        }""")
        await pg.mouse.click(tab_click['x'], tab_click['y'])
        await pg.wait_for_timeout(120)
        assert await pg.evaluate("Scenes.album.tab") == 'photos', 'Widescreen pointer click did not map to canvas coords!'
        await pg.set_viewport_size({'width': 390, 'height': 844})
        await pg.wait_for_timeout(150)
        print('[PASS] 6: Widescreen Mac/iPad layout, button alignment & pointer mapping')

        # ------------------------------------------------------------------
        # 7. Weekly photo cap (52), album pagination, zoom (no back bleed), HD PNG & Ending PNG
        # ------------------------------------------------------------------
        cap_count = await pg.evaluate("""() => {
            SAVE = freshSave();
            SAVE.photos = [];
            for (let w = 1; w <= 55; w++) {
                G.endedDay = w * 7;
                SAVE.weekMoney = 50000;
                Scenes.weekend.enter();
            }
            return { len: SAVE.photos.length, firstW: SAVE.photos[0].w, lastW: SAVE.photos[SAVE.photos.length - 1].w };
        }""")
        assert cap_count == {'len': 52, 'firstW': 4, 'lastW': 55}, f'Weekly photo cap mismatch: {cap_count}'

        # Seed 18 photos and test pagination (8/page -> 3 pages)
        await pg.evaluate("""() => {
            devState(45, { money: 5000 });
            SAVE.photos = Array.from({ length: 18 }, (_, i) => ({
                w: i + 1,
                st: ['dragon', 'snow', 'cloud', 'octo', 'plant'].slice(0, (i % 5) + 1),
                ok: i !== 3
            }));
            save();
            go('album');
            Scenes.album.tab = 'photos';
        }""")
        await pg.wait_for_timeout(200)
        await pg.screenshot(path=os.path.join(OUT, 'v32_album_page1.png'))

        alb1 = await pg.evaluate("() => ({ page: Scenes.album.page, cards: Scenes.album.cards.length, firstW: Scenes.album.cards[0].p.w, hasPrev: !!Scenes.album.bPrev, hasNext: !!Scenes.album.bNext, hasBack: !!Scenes.album.b })")
        assert alb1 == {'page': 0, 'cards': 8, 'firstW': 1, 'hasPrev': True, 'hasNext': True, 'hasBack': True}, alb1

        # Next page -> page 1 (weeks 9..16)
        await pg.evaluate("() => { const b = Scenes.album.bNext; Scenes.album.down(b.x + b.w/2, b.y + b.h/2); }")
        await pg.wait_for_timeout(150)
        alb2 = await pg.evaluate("() => ({ page: Scenes.album.page, cards: Scenes.album.cards.length, firstW: Scenes.album.cards[0].p.w })")
        assert alb2 == {'page': 1, 'cards': 8, 'firstW': 9}, alb2

        # Next page -> page 2 (weeks 17..18)
        await pg.evaluate("() => { const b = Scenes.album.bNext; Scenes.album.down(b.x + b.w/2, b.y + b.h/2); }")
        await pg.wait_for_timeout(150)
        alb3 = await pg.evaluate("() => ({ page: Scenes.album.page, cards: Scenes.album.cards.length, firstW: Scenes.album.cards[0].p.w })")
        assert alb3 == {'page': 2, 'cards': 2, 'firstW': 17}, alb3

        # Prev page -> page 1, click first card to zoom
        await pg.evaluate("() => { const b = Scenes.album.bPrev; Scenes.album.down(b.x + b.w/2, b.y + b.h/2); }")
        await pg.wait_for_timeout(120)
        await pg.evaluate("() => { const c = Scenes.album.cards[0]; Scenes.album.down(c.x + c.w/2, c.y + c.h/2); }")
        await pg.wait_for_timeout(180)
        await pg.screenshot(path=os.path.join(OUT, 'v32_album_zoom.png'))

        zoom_st = await pg.evaluate("""() => ({
            zoomW: Scenes.album.zoom && Scenes.album.zoom.w,
            backBtn: Scenes.album.b,
            prevBtn: Scenes.album.bPrev,
            nextBtn: Scenes.album.bNext,
            hasSave: !!Scenes.album.bSave,
            hasClose: !!Scenes.album.bClose
        })""")
        assert zoom_st['zoomW'] == 9, zoom_st
        assert zoom_st['backBtn'] is None and zoom_st['prevBtn'] is None and zoom_st['nextBtn'] is None, f'Underlying buttons still drawn in zoom!: {zoom_st}'
        assert zoom_st['hasSave'] and zoom_st['hasClose'], zoom_st

        # Export HD polaroid PNG from zoom modal
        async with pg.expect_download() as dl_info:
            await pg.evaluate("() => { const b = Scenes.album.bSave; Scenes.album.down(b.x + b.w/2, b.y + b.h/2); }")
        dl = await dl_info.value
        polaroid_path = os.path.join(OUT, dl.suggested_filename)
        await dl.save_as(polaroid_path)
        pw, ph = read_png_size(polaroid_path)
        assert dl.suggested_filename == 'normal-cafe-week-9.png', dl.suggested_filename
        assert pw >= 900 and ph >= 900, f'Polaroid PNG not HD: {pw}x{ph}'

        # Close zoom modal -> underlying return button returns
        await pg.evaluate("() => { const b = Scenes.album.bClose; Scenes.album.down(b.x + b.w/2, b.y + b.h/2); }")
        await pg.wait_for_timeout(120)
        assert await pg.evaluate("() => Scenes.album.zoom === null && !!Scenes.album.b"), 'Zoom failed to close cleanly'

        # Ending scene Save Photo PNG button
        await pg.evaluate("() => { devJump('ending'); G.sceneT = 7; Scenes.ending.snapped = true; }")
        await pg.wait_for_timeout(200)
        await pg.screenshot(path=os.path.join(OUT, 'v32_ending.png'))
        has_end_save = await pg.evaluate("() => !!Scenes.ending.bSave && !!Scenes.ending.b")
        assert has_end_save, 'Ending scene missing Save Photo button'

        async with pg.expect_download() as dl_end_info:
            await pg.evaluate("() => { const b = Scenes.ending.bSave; Scenes.ending.down(b.x + b.w/2, b.y + b.h/2); }")
        dl_end = await dl_end_info.value
        ending_path = os.path.join(OUT, dl_end.suggested_filename)
        await dl_end.save_as(ending_path)
        ew, eh = read_png_size(ending_path)
        assert dl_end.suggested_filename.endswith('-ending.png'), dl_end.suggested_filename
        assert ew >= 800 and eh >= 800, f'Ending PNG not HD: {ew}x{eh}'
        print(f'[PASS] 7: Album cap=52, pagination, zoom (no back bleed), HD polaroid ({pw}x{ph}) & ending ({ew}x{eh}) PNG export')

        assert not errs, f'Unexpected errors during file:// tests: {errs}'
        await context.close()

        # ------------------------------------------------------------------
        # 4c. Service Worker registration & caching on http://127.0.0.1
        # ------------------------------------------------------------------
        server, port = start_http_server()
        try:
            http_ctx = await browser.new_context(viewport={'width': 390, 'height': 844}, device_scale_factor=2)
            await http_ctx.route('https://fonts.googleapis.com/**', lambda r: r.fulfill(status=200, content_type='text/css', body=''))
            await http_ctx.route('https://fonts.gstatic.com/**', lambda r: r.fulfill(status=200, body=b''))
            hpg = await http_ctx.new_page()
            herrs = []
            hpg.on('pageerror', lambda e: herrs.append(str(e)))
            hpg.on('console', lambda m: herrs.append(m.text) if m.type == 'error' else None)
            await hpg.goto(f'http://127.0.0.1:{port}/index.html', wait_until='load')
            sw_state = await hpg.evaluate("""async () => {
                const reg = await navigator.serviceWorker.ready;
                const keys = await caches.keys();
                const urls = [];
                for (const k of keys) {
                    const c = await caches.open(k);
                    for (const req of await c.keys()) urls.push(new URL(req.url).pathname);
                }
                return { active: !!reg.active, script: reg.active && reg.active.scriptURL, caches: keys, urls };
            }""")
            assert sw_state['active'] and sw_state['script'].endswith('/sw.js'), f'SW not active: {sw_state}'
            assert any('normal-cafe' in k for k in sw_state['caches']), f'Cache missing: {sw_state}'
            assert any(u.endswith('/manifest.json') for u in sw_state['urls']), f'manifest not cached: {sw_state}'
            assert not herrs, f'Errors on localhost SW test: {herrs}'
            await http_ctx.close()
            print('[PASS] 4c: Service Worker registered and cached core assets on localhost')
        finally:
            server.shutdown()

        await browser.close()
        print('ALL v3.2 CHECKS PASSED!')


if __name__ == '__main__':
    asyncio.run(main())
