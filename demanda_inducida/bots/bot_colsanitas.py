import os
import asyncio
import tempfile
from datetime import datetime
from playwright.async_api import async_playwright
from .base_bot import BaseEPSBot

class BotColsanitas(BaseEPSBot):
    """
    Bot RPA para el Validador de Derechos de Colsanitas / EPS Sanitas.
    Tecnología destino: JBoss Seam / JavaServer Faces con protección Radware.
    """
    NOMBRE_EPS = "EPS Sanitas / Colsanitas"
    CODIGO_EPS = "colsanitas"

    def __init__(self, eps_user: str = None, eps_pass: str = None, default_headless: bool = True):
        super().__init__(default_headless=default_headless)
        self.eps_user = eps_user or os.getenv("EPS_SAN_USER", "1121926977.prest")
        self.eps_pass = eps_pass or os.getenv("EPS_SAN_PASS", "czzTbfEQ")

    async def consultar(
        self,
        doc_tipo: str,
        doc_num: str,
        headless: bool = None,
        evidencias_dir: str = None,
        **kwargs
    ) -> dict:
        is_headless = headless if headless is not None else self.default_headless
        dir_evidencias = self.obtener_evidencias_dir(evidencias_dir)
        
        doc_limpio = self.limpiar_documento(doc_num)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        evidencia_filename = f"evidencia_{self.CODIGO_EPS}_{doc_tipo}_{doc_limpio}_{timestamp}.png"
        evidencia_path = os.path.join(dir_evidencias, evidencia_filename)
        
        resultado = self.crear_estructura_resultado(doc_tipo, doc_limpio, evidencia_filename)
        fecha_minima = str(kwargs.get("fecha_minima") or "").strip()[:10]

        def _norm_fecha(val: str) -> str:
            import re as _re
            s = str(val or "").strip()
            m_iso = _re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
            if m_iso:
                return f"{int(m_iso.group(1)):04d}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
            m_lat = _re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", s)
            if m_lat:
                return f"{int(m_lat.group(3)):04d}-{int(m_lat.group(2)):02d}-{int(m_lat.group(1)):02d}"
            return ""
        
        base_hub = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        user_data_dir = os.path.join(base_hub, "data", ".session_colsanitas")
        storage_state_path = os.path.join(base_hub, "data", "colsanitas_state.json")
        os.makedirs(user_data_dir, exist_ok=True)

        async with async_playwright() as p:
            context = None
            page = None
            try:
                real_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
                launch_kwargs = {
                    "headless": is_headless,
                    "user_agent": real_ua,
                    "args": [
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--start-maximized"
                    ],
                    "no_viewport": True
                }
                if os.name == 'nt':
                    launch_kwargs["channel"] = "chrome"

                # Preferir storage_state JSON (portable, renovable desde Windows)
                if os.path.exists(storage_state_path):
                    browser = await p.chromium.launch(**{k: v for k, v in launch_kwargs.items() if k not in ("no_viewport", "user_agent")})
                    context = await browser.new_context(
                        storage_state=storage_state_path,
                        user_agent=real_ua,
                        no_viewport=True
                    )
                else:
                    context = await p.chromium.launch_persistent_context(
                        user_data_dir,
                        **launch_kwargs
                    )
                
                page = context.pages[0] if context.pages else await context.new_page()
                await self.stealth.apply_stealth_async(page)
                await self.activar_visor_en_vivo(page, is_headless, dir_evidencias)
                
                # 1. Login y navegación limpia al Validador
                login_url = "https://portal.colsanitas.com/sso/login?service=https%3A%2F%2Fappcore.colsanitas.com%2FValidadorDerechos%2Fpages%2Fgestion%2FValidacionDerechos.seam%3FflagConsulta%3D1"
                await page.goto(login_url, wait_until="domcontentloaded", timeout=45000)
                await asyncio.sleep(2)

                # Verificar si Radware WAF presenta CAPTCHA ("ANOMALY DETECTED")
                page_title = await page.title()
                page_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                if "Radware" in page_title or "ANOMALY DETECTED" in page_text or "shieldsquare" in page_text.lower():
                    if not is_headless:
                        print("[!] Escudo Radware / CAPTCHA detectado en Sanitas. Esperando resolución manual (hasta 90 segundos)...")
                        for _ in range(90):
                            await asyncio.sleep(1)
                            page_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                            if "ANOMALY DETECTED" not in page_text and "Radware" not in await page.title():
                                print("[OK] CAPTCHA resuelto.")
                                break
                    else:
                        resultado["status"] = "BLOQUEO_WAF_RADWARE"
                        resultado["estado_eps"] = "CAPTCHA_DETECTADO"
                        resultado["mensaje"] = "El portal de EPS Sanitas / Colsanitas activó el escudo antibot (Radware). Renueve la sesión: ejecute 'Exportar_Cookies_Colsanitas.py' en Windows y suba el JSON resultante al servidor."
                        await page.screenshot(path=evidencia_path, full_page=True)
                        return resultado
                
                # Verificar si solicita credenciales
                if await page.query_selector("#username"):
                    await page.fill("#username", self.eps_user)
                    await page.fill("#password", self.eps_pass)
                    await page.click("input[value='Ingresar']")
                    await asyncio.sleep(6)
                    
                # Forzar recarga limpia del formulario inicial de Validación de Derechos para no arrastrar pacientes previos
                await page.goto(
                    "https://appcore.colsanitas.com/ValidadorDerechos/pages/gestion/ValidacionDerechos.seam?flagConsulta=1", 
                    wait_until="domcontentloaded"
                )
                await asyncio.sleep(3)

                # Verificar si el validador interno también fue bloqueado por Radware
                page_title = await page.title()
                page_text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                if "Radware" in page_title or "ANOMALY DETECTED" in page_text:
                    resultado["status"] = "BLOQUEO_WAF_RADWARE"
                    resultado["estado_eps"] = "CAPTCHA_DETECTADO"
                    resultado["mensaje"] = "El validador de EPS Sanitas activó el escudo antibot (Radware). Renueve la sesión: ejecute 'Exportar_Cookies_Colsanitas.py' en Windows y suba el JSON resultante al servidor."
                    await page.screenshot(path=evidencia_path, full_page=True)
                    return resultado

                # 2. Seleccionar tipo de consulta por Documento (TDC)
                await page.evaluate("""() => {
                    const radio = document.getElementById('formaVDGeneral:radioTipoConsultaTipoDoc:0');
                    if (radio) { radio.checked = true; radio.click(); if (radio.onchange) radio.onchange(); }
                }""")
                await asyncio.sleep(2)
                
                # 3. Llenar tipo de doc y limpiar completamente el número anterior antes de escribir el nuevo
                try:
                    await page.select_option("select[id='formaVDGeneral:selectOneTipoDoc']", label=doc_tipo)
                except Exception:
                    await page.select_option("select[id='formaVDGeneral:selectOneTipoDoc']", value=doc_tipo)
                doc_sel = "input[id='formaVDGeneral:numDocumento']"
                await page.fill(doc_sel, "")
                await page.evaluate("""(sel) => {
                    const el = document.querySelector(sel);
                    if (el) { el.value = ''; }
                }""", doc_sel)
                await page.click(doc_sel)
                await page.fill(doc_sel, doc_limpio)
                await asyncio.sleep(1)
                
                # 4. Clic en la lupa de búsqueda
                await page.evaluate("""() => {
                    const btn = document.querySelector("a[title='Buscar por documento']") || document.querySelector("a.icono-buscar");
                    if (btn) btn.click();
                }""")
                await asyncio.sleep(4)
                
                # 5. Seleccionar Compañía 'Todas'
                cia_sel = "select[id='formaVDGeneral:selectOneCiaId']"
                await page.select_option(cia_sel, value="Todas")
                await page.evaluate("""(sel) => {
                    const el = document.querySelector(sel);
                    if (el && el.onchange) el.onchange();
                }""", cia_sel)
                await asyncio.sleep(4)
                
                # 6. Seleccionar Contrato EPS
                selected_contract = await page.evaluate("""() => {
                    const labels = document.querySelectorAll("label");
                    for (let lbl of labels) {
                        if (lbl.innerText && lbl.innerText.includes("EPS") && lbl.innerText.includes("REGIMEN CONTRIBUTIVO")) {
                            lbl.click();
                            const inp = document.getElementById(lbl.getAttribute('for')) || lbl.querySelector('input');
                            if (inp) { inp.checked = true; inp.click(); }
                            return lbl.innerText.trim();
                        }
                    }
                    if (labels.length > 0) {
                        for (let lbl of labels) {
                            if (lbl.getAttribute('for') && lbl.getAttribute('for').includes('selectOnePlanFam')) {
                                lbl.click();
                                return lbl.innerText.trim();
                            }
                        }
                    }
                    return null;
                }""")
                await asyncio.sleep(2)
                
                if not selected_contract:
                    resultado["status"] = "SIN_CONTRATO"
                    resultado["mensaje"] = "No se encontraron contratos activos en EPS para este documento."
                    await page.screenshot(path=evidencia_path, full_page=True)
                    return resultado
                    
                # 7. Clic en Continuar (hacia vista de paciente)
                await page.click("input[id='formaVDGeneral:btnConsultarUsuario']")
                await asyncio.sleep(8)
                
                # 8. Clic en 'Servicios con Autorización'
                lbl_selector = "label[for='formaVDGeneral:servicios:includeViasIngreso:formViaIngreso:j_id165:1']"
                lbl_locator = page.locator(lbl_selector)
                box = await lbl_locator.bounding_box()
                if box:
                    await page.mouse.click(box['x'] + 10, box['y'] + 10)
                else:
                    await page.evaluate("""() => {
                        const labels = Array.from(document.querySelectorAll("label"));
                        for (let l of labels) {
                            if (l.innerText && l.innerText.toLowerCase().includes('servicios con autorizaci')) {
                                l.click();
                            }
                        }
                    }""")
                await asyncio.sleep(3)
                
                # 9. Clic en Continuar Paso 0 -> Paso 1 (Información de Servicio)
                btn_paso0_id = "formaVDGeneral:servicios:includeSeleccionUsuario:formaSeleccionUsuario:continuarPaso0"
                await page.evaluate(f"""() => {{
                    const btn = document.getElementById('{btn_paso0_id}');
                    if (btn) btn.click();
                }}""")
                await asyncio.sleep(8)
                
                # 10. Tomar captura de pantalla de evidencia
                # 10. Esperar renderizado de la tabla o mensaje de alerta
                await asyncio.sleep(5)
                await page.screenshot(path=evidencia_path, full_page=True)
                
                # 11. Extraer datos de la pantalla de volantes
                body_text = await page.evaluate("() => document.body.innerText")
                
                # Extraer datos de la tabla de autorizaciones
                volante_data = await page.evaluate("""() => {
                    let res = null;
                    const rows = Array.from(document.querySelectorAll("tr"));
                    
                    // 1. Buscar fila principal con número de autorización (7-12 dígitos en cualquier columna)
                    for (let r of rows) {
                        const cells = Array.from(r.querySelectorAll("td")).map(c => c.innerText.trim());
                        for (let i = 0; i < cells.length; i++) {
                            if (/^[0-9]{7,12}$/.test(cells[i])) {
                                res = {
                                    num_autorizacion: cells[i],
                                    tipo: cells[i+1] || '',
                                    fecha_aprobacion: cells[i+2] || '',
                                    fecha_vigencia: cells[i+3] || '',
                                    estado: cells[i+4] || 'APROBADA',
                                    prestador: cells[i+5] || '',
                                    cups: '',
                                    servicio: ''
                                };
                                break;
                            }
                        }
                        if (res) break;
                    }
                    
                    // 2. Si se encontró autorización, buscar CUPS (código de 6 dígitos) y descripción del servicio
                    if (res) {
                        for (let r of rows) {
                            const cells = Array.from(r.querySelectorAll("td")).map(c => c.innerText.trim());
                            for (let i = 0; i < cells.length; i++) {
                                if (/^[0-9]{6}$/.test(cells[i])) {
                                    res.cups = cells[i];
                                    res.servicio = cells[i+1] || '';
                                    break;
                                }
                            }
                            if (res.cups) break;
                        }
                    }
                    return res;
                }""")
                
                if volante_data and volante_data.get("num_autorizacion"):
                    f_aprob_iso = _norm_fecha(volante_data.get("fecha_aprobacion"))
                    if fecha_minima and f_aprob_iso and f_aprob_iso < fecha_minima:
                        resultado["status"] = "SIN_VOLANTE"
                        resultado["estado_eps"] = "VOLANTE_ANTERIOR"
                        resultado["mensaje"] = f"El volante #{volante_data['num_autorizacion']} tiene fecha {f_aprob_iso}, anterior a la orden ({fecha_minima})."
                        return resultado
                    resultado["status"] = "AUTORIZADO"
                    resultado["estado_eps"] = volante_data.get("estado", "APROBADA")
                    resultado["num_autorizacion"] = volante_data["num_autorizacion"]
                    resultado["cups"] = volante_data.get("cups")
                    resultado["servicio"] = volante_data.get("servicio")
                    resultado["fecha_aprobacion"] = volante_data.get("fecha_aprobacion")
                    resultado["fecha_vigencia"] = volante_data.get("fecha_vigencia")
                    resultado["prestador"] = volante_data.get("prestador")
                    resultado["procedimientos"] = [{
                        "cups": volante_data.get("cups") or "",
                        "codigo_servicio": volante_data.get("cups") or "",
                        "servicio": volante_data.get("servicio") or "",
                        "cantidad": "1",
                        "num_autorizacion": volante_data["num_autorizacion"],
                        "estado": volante_data.get("estado", "APROBADA"),
                        "fecha_aprobacion": volante_data.get("fecha_aprobacion") or "",
                        "fecha_vigencia": volante_data.get("fecha_vigencia") or "",
                        "prestador": volante_data.get("prestador") or ""
                    }]
                    resultado["mensaje"] = f"Volante #{volante_data['num_autorizacion']} vigente hasta {volante_data.get('fecha_vigencia')}."
                elif "no tiene volantes expedidos" in body_text:
                    resultado["status"] = "SIN_VOLANTE"
                    resultado["estado_eps"] = "SIN_VOLANTES"
                    resultado["mensaje"] = "El usuario no tiene volantes expedidos para el prestador."
                else:
                    resultado["status"] = "SIN_VOLANTE"
                    resultado["estado_eps"] = "SIN_VOLANTES"
                    resultado["mensaje"] = "No se encontraron volantes activos expedidos en el portal."
                        
            except Exception as e:
                resultado["status"] = "ERROR"
                resultado["mensaje"] = str(e)
                if page:
                    try:
                        await page.screenshot(path=evidencia_path, full_page=True)
                    except:
                        pass
            finally:
                if context:
                    try:
                        await context.close()
                    except:
                        pass
                        
            return resultado
