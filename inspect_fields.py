"""Inspect live form controls + pop-out windows (Google Pay ready). Python 3.10+; pip install playwright."""

import argparse
import csv
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright


# Keep closed roots accessible to the inspector without changing their mode.
INIT_SCRIPT = r"""(() => {
    const key = Symbol.for('hebron.inspector.roots');
    if (window[key]) return;
    const roots = new WeakMap();
    Object.defineProperty(window, key, {value: roots});
    const original = Element.prototype.attachShadow;
    Element.prototype.attachShadow = function(init) {
        const root = Reflect.apply(original, this, [init]);
        roots.set(this, root);
        return root;
    };
})();"""


# Google Pay specific init script - bypasses COOP/COEP and anti-bot
GPAY_INIT_SCRIPT = r"""(() => {
    // Override navigator.webdriver
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    // Override permissions API
    const originalQuery = navigator.permissions?.query;
    if (originalQuery) {
        navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications' || parameters.name === 'geolocation'
                ? Promise.resolve({state: 'granted'})
                : originalQuery(parameters)
        );
    }
    // Mock chrome.runtime for extensions
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) window.chrome.runtime = {};
    // Remove automation indicators
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
})();"""


def print_banner():
    art = r"""
                              |
                              |
                         .-=======-.
                       .'###########'.
                      /###############\
                     |#################|
                     |#################|
                      \###############/
             /\        '.###########.'        /\
            /  \         '-.#####.-'         /  \
           /    \           |###|           /    \
          /      '----------/#####\----------'      \
         /                 |#####|                 \
        /     /------------|#####|------------\     \
             /             |#####|             \
            /      .-------\#####/-------.      \
           /      /         \###/         \      \
          /      /     .----|ooo|----.     \      \
         /      /     /     |o o|     \     \      \
               /     /      \___/      \     \
              /     /        V V        \     \
             /     /                     \     \
                /                       \
               /                         \
              /                           \

                       coded by HEBRON
                 I N S P E C T O R   D O M
    """
    print(art)


EXTRACT = r"""({includeHidden, captureValues}) => {
    const rows = [];
    const candidates = 'input,textarea,select,button,[contenteditable],[role],[id],[name]';
    const textTypes = new Set(['text','email','password','search','tel','url',
        'number','date','datetime-local','month','week','time']);
    const buttonTypes = new Set(['button','submit','reset','image']);
    const textRoles = new Set(['textbox','searchbox','combobox','spinbutton']);
    const short = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 300);
    function selector(el, root) {
        if (el.id) {
            const id = '#' + CSS.escape(el.id);
            if (root.querySelectorAll(id).length === 1) return id;
        }
        const parts = [];
        for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
            const tag = CSS.escape(node.localName);
            const siblings = node.parentNode ? [...node.parentNode.children]
                .filter(x => x.localName === node.localName) : [node];
            parts.unshift(tag + ':nth-of-type(' + (siblings.indexOf(node) + 1) + ')');
            if (node.parentNode === root) break;
        }
        return parts.join(' > ');
    }
    const capturedRoots = window[Symbol.for('hebron.inspector.roots')];
    function scan(root, hosts, ancestorsVisible) {
        for (const el of root.querySelectorAll(candidates)) {
            const tag = el.localName;
            const type = tag === 'input' || tag === 'button' ? el.type : null;
            const role = (el.getAttribute('role') || '').toLowerCase().split(/\s+/)[0];
            const button = tag === 'button' || (tag === 'input' && buttonTypes.has(type))
                || role === 'button';
            const editable = el.isContentEditable &&
                (!el.parentElement || !el.parentElement.isContentEditable);
            const field = tag === 'input' || tag === 'textarea'
                || tag === 'select' || editable || textRoles.has(role);
            if (!button && !field && !el.hasAttribute('id') && !el.hasAttribute('name')) continue;
            const style = getComputedStyle(el);
            const visible = ancestorsVisible && style.visibility !== 'hidden' &&
                style.visibility !== 'collapse' && el.getClientRects().length > 0 &&
                (typeof el.checkVisibility !== 'function' ||
                    el.checkVisibility({checkVisibilityCSS:true, checkOpacity:true}));
            if (!includeHidden && !visible) continue;
            const label = el.labels ? [...el.labels].map(l => short(l.textContent)).join(' | ') : '';
            const labelledby = (el.getAttribute('aria-labelledby') || '').split(/\s+/)
                .filter(Boolean).map(id => root.getElementById(id))
                .filter(Boolean).map(l => short(l.textContent)).join(' | ');
            rows.push({kind:button ? 'button' : field ? 'field' : 'element', tag, type,
                id:el.getAttribute('id'), name:el.getAttribute('name'),
                label:label || labelledby || '',
                aria_label:el.getAttribute('aria-label'),
                placeholder:el.getAttribute('placeholder'), role:role || null,
                text:button ? short(tag === 'input' ? el.value : el.textContent) : '',
                value:captureValues && !button ?
                    (tag === 'select' && el.multiple ? [...el.selectedOptions].map(o => o.value) :
                    typeof el.value === 'string' ? el.value :
                    el.isContentEditable ? el.textContent :
                    el.getAttribute('aria-valuetext') ?? el.textContent) : null,
                visible, disabled:el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true',
                readonly:el.hasAttribute('readonly'), required:el.hasAttribute('required'),
                css:selector(el, root), shadow_hosts:hosts,
                id_matches:el.id ? root.querySelectorAll('#' + CSS.escape(el.id)).length : 0,
                name_matches:el.hasAttribute('name') ? [...root.querySelectorAll('[name]')]
                    .filter(x => x.getAttribute('name') === el.getAttribute('name')).length : 0});
        }
        for (const host of root.querySelectorAll('*')) {
            const shadow = host.shadowRoot || capturedRoots?.get(host);
            if (shadow) scan(shadow,
                [...hosts, selector(host, root)], ancestorsVisible &&
                host.getClientRects().length > 0 && getComputedStyle(host).visibility !== 'hidden');
            if (includeHidden && host.localName === 'template') {
                scan(host.content, [...hosts, 'template-content:' + selector(host, root)], false);
            }
        }
    }
    scan(document, [], true);
    return rows;
}"""


def inspect_page(page, include_hidden=True, capture_values=True, page_label="main"):
    """Return actual attributes, selectors and optionally current field values."""
    report = {
        'page_label': page_label,
        'url': page.url,
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'capture_values': capture_values,
        'elements': [],
        'errors': [],
        'notes': [
            'Snapshot of the current DOM; IDs may change after navigation/reload.',
            'CSS selectors apply inside frame_path and shadow_hosts in order. template-content: means enter HTMLTemplateElement.content; closed roots require the instrumented registry.',
            'Closed roots created through instrumented attachShadow are inspected; pre-existing/declarative closed roots and canvas-only widgets may be unavailable.',
            'Missing id/name attributes are null; no identifiers are invented.',
        ],
    }

    def visit(frame, path):
        try:
            for row in frame.evaluate(EXTRACT, {
                'includeHidden': include_hidden, 'captureValues': capture_values,
            }):
                row.update(frame_path=path, frame_url=frame.url, frame_name=frame.name)
                report['elements'].append(row)
        except Error as exc:
            report['errors'].append({'frame_path': path, 'message': str(exc)})
        for index, child in enumerate(frame.child_frames):
            visit(child, path + [index])

    visit(page.main_frame, [])
    return report


def write_report(report, prefix):
    prefix = Path(prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    json_path = Path(str(prefix) + '.json')
    csv_path = Path(str(prefix) + '.csv')
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    columns = ['page_label', 'kind', 'tag', 'type', 'id', 'name', 'label', 'aria_label',
               'placeholder', 'text', 'value', 'role', 'visible', 'disabled', 'readonly',
               'required', 'id_matches', 'name_matches', 'css', 'shadow_hosts',
               'frame_path', 'frame_url', 'frame_name']
    with csv_path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for row in report['elements']:
            flat = dict(row)
            for key in ('shadow_hosts', 'frame_path'):
                flat[key] = json.dumps(flat[key], ensure_ascii=False)
            if isinstance(flat.get('value'), list):
                flat['value'] = json.dumps(flat['value'], ensure_ascii=False)
            # Prevent spreadsheet formulas from site-controlled attribute strings.
            for key, value in flat.items():
                if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                    flat[key] = "'" + value
            writer.writerow(flat)
    return json_path, csv_path


def write_combined_report(all_reports, prefix):
    """Write combined JSON/CSV for all pages."""
    prefix = Path(prefix)
    prefix.parent.mkdir(parents=True, exist_ok=True)
    combined = {
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'total_pages': len(all_reports),
        'pages': all_reports,
    }
    json_path = Path(str(prefix) + '_all.json')
    csv_path = Path(str(prefix) + '_all.csv')
    json_path.write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding='utf-8')
    
    columns = ['page_label', 'page_url', 'kind', 'tag', 'type', 'id', 'name', 'label', 'aria_label',
               'placeholder', 'text', 'value', 'role', 'visible', 'disabled', 'readonly',
               'required', 'id_matches', 'name_matches', 'css', 'shadow_hosts',
               'frame_path', 'frame_url', 'frame_name']
    with csv_path.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for page_report in all_reports:
            page_label = page_report.get('page_label', 'unknown')
            page_url = page_report.get('url', '')
            for row in page_report['elements']:
                flat = dict(row)
                flat['page_label'] = page_label
                flat['page_url'] = page_url
                for key in ('shadow_hosts', 'frame_path'):
                    flat[key] = json.dumps(flat[key], ensure_ascii=False)
                if isinstance(flat.get('value'), list):
                    flat['value'] = json.dumps(flat['value'], ensure_ascii=False)
                for key, value in flat.items():
                    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                        flat[key] = "'" + value
                writer.writerow(flat)
    return json_path, csv_path


def create_browser_context(pw, headless=False, user_data_dir=None):
    """Create browser with anti-detection and Google Pay compatibility."""
    # Browser launch args - optimized for Google Pay popups
    launch_args = [
        '--disable-blink-features=AutomationControlled',
        '--enable-web-security',
        '--enable-site-isolation-trials',
        '--enable-features=IsolateOrigins,site-per-process,CrossSiteDocumentBlockingIfIsolating,CrossSiteDocumentBlockingAlways',
        '--allow-running-insecure-content',
        '--disable-popup-blocking',
        '--disable-notifications',
        '--disable-infobars',
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-background-timer-throttling',
        '--disable-backgrounding-occluded-windows',
        '--disable-renderer-backgrounding',
        '--disable-ipc-flooding-protection',
        '--password-store=basic',
        '--use-mock-keychain',
    ]
    
    if headless:
        launch_args.extend(['--headless=new', '--disable-gpu'])
    
    # Context options - realistic browser fingerprint
    context_options = {
        'user_agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        'viewport': {'width': 1366, 'height': 768},
        'screen': {'width': 1920, 'height': 1080},
        'device_scale_factor': 1,
        'is_mobile': False,
        'has_touch': False,
        'locale': 'pt-BR',
        'timezone_id': 'America/Sao_Paulo',
        'geolocation': {'longitude': -43.1729, 'latitude': -22.9068},  # Rio de Janeiro
        'permissions': ['geolocation', 'notifications', 'clipboard-read', 'clipboard-write'],
        'color_scheme': 'light',
        'reduced_motion': 'reduce',
        'forced_colors': 'none',
        'java_script_enabled': True,
        'bypass_csp': True,
        'ignore_https_errors': True,
        'record_video_dir': None,
        'record_video_size': None,
        'args': launch_args,
    }
    
    if user_data_dir:
        # Use persistent context for user_data_dir (required for persistent profile)
        print(f'[GPAY] Iniciando contexto persistente em: {user_data_dir}')
        context = pw.chromium.launch_persistent_context(user_data_dir, headless=headless, **context_options)
        browser = None  # Will be set from context
        # Get browser from context for closing later
        for page in context.pages:
            browser = page.context.browser
            break
        if browser is None and context.pages:
            browser = context.pages[0].context.browser
    else:
        browser = pw.chromium.launch(headless=headless, args=launch_args)
        context = browser.new_context(**context_options)
    
    # Add init scripts for anti-detection and Shadow DOM
    context.add_init_script(INIT_SCRIPT)
    context.add_init_script(GPAY_INIT_SCRIPT)
    
    return browser, context


def wait_for_gpay_popup(page, timeout=60000):
    """Wait for Google Pay popup to fully load."""
    print('\n[GPAY] Aguardando popup do Google Pay carregar...')
    try:
        # Wait for popup to appear
        with page.expect_popup(timeout=timeout) as popup_info:
            # The popup should already be triggered by user action
            pass
        popup = popup_info.value
        print(f'[GPAY] Popup detectado: {popup.url}')
        
        # Wait for Google Pay to load - try multiple strategies
        try:
            popup.wait_for_load_state('domcontentloaded', timeout=30000)
        except BrowserTimeout:
            print('[GPAY] Timeout no domcontentloaded, tentando networkidle...')
            try:
                popup.wait_for_load_state('networkidle', timeout=30000)
            except BrowserTimeout:
                print('[GPAY] Timeout no networkidle, continuando mesmo assim...')
        
        # Additional wait for Google Pay specific content
        popup.wait_for_timeout(3000)
        
        # Check if still loading
        try:
            loading = popup.locator('text=carregando, text=Carregando, text=loading, [role="progressbar"], .loading, #loading').first
            if loading.count() > 0:
                print('[GPAY] Detectado indicador de carregamento, aguardando mais...')
                popup.wait_for_function(
                    "() => !document.querySelector('text=carregando, text=Carregando, text=loading, [role=progressbar], .loading, #loading')",
                    timeout=30000
                )
        except Error:
            pass
        
        print('[GPAY] Popup pronto para inspeção!')
        return popup
        
    except BrowserTimeout:
        print('[GPAY] Timeout aguardando popup - verificando se abriu em nova aba...')
        # Check context pages for pay.google.com
        for p in page.context.pages:
            if 'pay.google.com' in p.url or 'payments.google.com' in p.url:
                print(f'[GPAY] Encontrado em aba existente: {p.url}')
                return p
        raise


def main():
    print_banner()
    parser = argparse.ArgumentParser(description='Busca id/name reais de campos e botoes no DOM, incluindo pop-outs (Google Pay ready).')
    parser.add_argument('url', nargs='?', help='URL http(s); se omitida, pergunta ao iniciar')
    parser.add_argument('--interactive', action='store_true', help='Preencher e digitar pronto para coletar (padrao com janela)')
    parser.add_argument('--headless', action='store_true', help='Executar sem janela')
    parser.add_argument('--all', action='store_true', dest='include_hidden', default=True, help='Incluir ocultos (padrao)')
    parser.add_argument('--visible-only', action='store_false', dest='include_hidden', help='Somente elementos visiveis')
    parser.add_argument('--capture-values', action='store_true', default=True, help='Salvar valores atuais dos campos (padrao)')
    parser.add_argument('--no-values', action='store_false', dest='capture_values', help='Coletar somente estrutura, sem valores')
    parser.add_argument('--wait', type=float, default=3, help='Espera apos carregar, em segundos (padrao: 3)')
    parser.add_argument('--timeout', type=float, default=60, help='Timeout de navegacao em segundos (padrao: 60 para GPay)')
    parser.add_argument('--output', default='campos', help='Prefixo dos arquivos JSON/CSV')
    parser.add_argument('--capture-popups', action='store_true', default=True, help='Capturar DOM de popups/janelas abertas (padrao: ativado)')
    parser.add_argument('--no-popups', action='store_false', dest='capture_popups', help='Ignorar popups, so pagina principal')
    parser.add_argument('--popup-wait', type=float, default=5, help='Espera apos abrir popup antes de capturar (segundos, padrao: 5 para GPay)')
    parser.add_argument('--max-popups', type=int, default=10, help='Maximo de popups para capturar')
    parser.add_argument('--gpay-mode', action='store_true', help='Modo otimizado para Google Pay (perfil persistente, timeouts maiores)')
    parser.add_argument('--user-data-dir', help='Diretorio para perfil persistente (padrao: temp/playwright-gpay)')
    args = parser.parse_args()
    
    if args.interactive and args.headless:
        parser.error('--interactive exige janela; remova --headless')
    if args.wait < 0 or args.timeout <= 0:
        parser.error('--wait deve ser >= 0; --timeout deve ser > 0')
    
    interactive = not args.headless
    url = (args.url or input('URL do site: ')).strip()
    if '://' not in url:
        url = 'https://' + url
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        parser.error('Informe uma URL http:// ou https:// valida')

    # Setup user data directory for persistent profile (critical for GPay)
    user_data_dir = args.user_data_dir
    if args.gpay_mode and not user_data_dir:
        user_data_dir = str(Path(tempfile.gettempdir()) / 'playwright-gpay-profile')
        print(f'[GPAY] Usando perfil persistente: {user_data_dir}')
    
    try:
        with sync_playwright() as pw:
            browser, context = create_browser_context(pw, headless=args.headless, user_data_dir=user_data_dir)
            try:
                page = context.new_page()
                
                # Track all pages including popups
                all_pages = [page]
                popup_pages = []
                
                def on_popup(popup_page):
                    print(f"\n[POPUP DETECTADO] {popup_page.url}")
                    popup_pages.append(popup_page)
                    all_pages.append(popup_page)
                    # Check if it's Google Pay
                    if 'pay.google.com' in popup_page.url or 'payments.google.com' in popup_page.url:
                        print('[GPAY] Popup do Google Pay detectado!')
                
                page.on('popup', on_popup)
                
                # Also listen for new pages from context
                def on_page(new_page):
                    if new_page not in all_pages:
                        print(f"\n[NOVA PAGINA] {new_page.url}")
                        all_pages.append(new_page)
                        if new_page != page:
                            popup_pages.append(new_page)
                
                context.on('page', on_page)
                
                warnings = []
                try:
                    print(f'\n[Navegando para] {url}')
                    response = page.goto(url, wait_until='domcontentloaded', timeout=args.timeout * 1000)
                    if response and response.status >= 400:
                        warnings.append(f'HTTP {response.status}: confira se a pagina esperada foi carregada.')
                    print('[OK] Pagina principal carregada')
                except BrowserTimeout:
                    warnings.append('Tempo de navegacao esgotado; inspecionando o DOM disponivel.')
                    print('[AVISO] Timeout na navegacao principal, continuando...')
                
                if interactive:
                    print('\n' + '='*60)
                    print('MODO INTERATIVO - GOOGLE PAY READY')
                    print('='*60)
                    print('1. Navegue até o formulário/checkout')
                    print('2. CLIQUE em "Continue with GPay" / "Pagar com Google Pay"')
                    print('3. O popup DO VAI ABRIR E CARREGAR (aguarde o carregamento)')
                    print('4. Se pedir login Google, FAÇA LOGIN NO POPUP')
                    print('5. Quando o popup estiver PRONTO (mostrando cartões/opções),')
                    print('   volte AQUI no terminal e digite: pronto')
                    print('='*60)
                    print('Valores: ' + ('ativados' if args.capture_values else 'desativados (--no-values)'))
                    print(f'Popups: {"capturar" if args.capture_popups else "ignorar"}')
                    if args.gpay_mode:
                        print('Modo GPay: ATIVADO (perfil persistente, timeouts estendidos)')
                    print('='*60 + '\n')
                    
                    while input('Digite pronto aqui no terminal para coletar: ').strip().casefold() != 'pronto':
                        print('Aguardando: termine de preencher e digite pronto.')
                    
                    # Wait for any pending popups to load
                    if args.capture_popups and popup_pages:
                        print(f'\nAguardando {args.popup_wait}s para popups finalizarem carregamento...')
                        page.wait_for_timeout(args.popup_wait * 1000)
                        
                        # Extra wait for Google Pay popups
                        for pp in popup_pages:
                            if not pp.is_closed() and ('pay.google.com' in pp.url or 'payments.google.com' in pp.url):
                                print('[GPAY] Detectado popup GPay, aguardando estabilizar...')
                                try:
                                    pp.wait_for_load_state('domcontentloaded', timeout=30000)
                                    pp.wait_for_timeout(3000)
                                except Error:
                                    pass
                else:
                    page.wait_for_timeout(args.wait * 1000)
                    if args.capture_popups:
                        page.wait_for_timeout(args.popup_wait * 1000)
                
                # Capture from all pages
                all_reports = []
                page_num = 0
                
                for p in all_pages:
                    if p.is_closed():
                        continue
                    page_num += 1
                    label = 'main' if p == page else f'popup_{page_num-1}'
                    # Special label for Google Pay
                    if 'pay.google.com' in p.url or 'payments.google.com' in p.url:
                        label = 'gpay_popup'
                    try:
                        report = inspect_page(p, args.include_hidden, capture_values=args.capture_values, page_label=label)
                        report['warnings'] = warnings if p == page else []
                        all_reports.append(report)
                        print(f"\n=== {label.upper()} ({p.url}) ===")
                        print(f"Elementos: {len(report['elements'])} | Erros frames: {len(report['errors'])}")
                        for index, row in enumerate(report['elements'], 1):
                            print(f"\n[{index}] {row['kind']} <{row['tag']}> type={row['type'] or '-'}")
                            print(f"  id={row['id']!r}  name={row['name']!r}")
                            if args.capture_values and row['kind'] == 'field':
                                print(f"  valor={row['value']!r}")
                            print(f"  label={row['label'] or row['aria_label'] or row['text'] or '-'}")
                            print(f"  css={row['css']}")
                            if row['shadow_hosts'] or row['frame_path']:
                                print(f"  frame={row['frame_path']} shadow={row['shadow_hosts']}")
                    except Error as exc:
                        print(f"Erro ao inspecionar {label}: {exc}")
                        all_reports.append({
                            'page_label': label,
                            'url': p.url,
                            'captured_at': datetime.now(timezone.utc).isoformat(),
                            'elements': [],
                            'errors': [{'message': str(exc)}],
                        })
                
                # Write individual reports
                for i, report in enumerate(all_reports):
                    label = report['page_label']
                    prefix = Path(args.output) / label
                    paths = write_report(report, prefix)
                    for warning in report.get('warnings', []):
                        print('AVISO:', warning)
                    for path in paths:
                        print(path.resolve())
                
                # Write combined report
                if len(all_reports) > 1:
                    combined_paths = write_combined_report(all_reports, args.output)
                    print(f"\n--- RELATORIO COMBINADO ---")
                    for path in combined_paths:
                        print(path.resolve())
                
                total_elements = sum(len(r['elements']) for r in all_reports)
                total_errors = sum(len(r['errors']) for r in all_reports)
                print(f"\nTotal: {len(all_reports)} paginas | {total_elements} elementos | {total_errors} erros em frames.")
                return 2 if total_errors > 0 else 0
            finally:
                # Close context (handles both regular and persistent contexts)
                try:
                    context.close()
                except Error:
                    pass
                # If browser exists separately (non-persistent), close it
                if browser is not None:
                    try:
                        browser.close()
                    except Error:
                        pass
    except (Error, OSError) as exc:
        print(f'Erro: {exc}', file=sys.stderr)
        print('Instalacao: python -m pip install playwright; python -m playwright install chromium', file=sys.stderr)
        return 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print('\nCancelado.', file=sys.stderr)
        raise SystemExit(130)