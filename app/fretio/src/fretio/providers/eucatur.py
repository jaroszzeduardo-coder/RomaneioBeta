"""Provider Eucatur - Sistema SSW de Transportes."""
from datetime import datetime
from typing import Optional, Any
import asyncio
import re
from playwright.async_api import async_playwright, Page, TimeoutError as PlaywrightTimeoutError
from fretio.providers.base import ProviderBase
from fretio.providers.provider_utils import _sanitize_ssw_xml_excerpt
from fretio.models import Cotacao
from fretio.quotation_contract import QuoteRequest, QuoteResponse
from fretio.logging_conf import get_logger

logger = get_logger(__name__)

_CUBAGEM_AUSENTE_MSG = (
    "Cubagem do romaneio não encontrada. Verifique se o romaneio possui cubagem "
    "calculada antes de cotar com COOPEX/EUCATUR."
)


class EucaturProvider(ProviderBase):
    """Provider Eucatur via portal SSW (tms.ssw.inf.br)."""

    LOGIN_URL = "https://tms.ssw.inf.br/bin/ssw0422"
    COTACAO_URL = "https://tms.ssw.inf.br/bin/ssw1608"
    _WAF_TIMEOUT_S = 45.0
    _RECAPTCHA_TIMEOUT_S = 25.0
    # O interstitial da AWS WAF recarrega sozinho quando o token sai. Enquanto
    # o Playwright está ligado, o desafio não conclui e a tela pede clique.
    _WAF_STATE_JS = """(() => {
        const url = String(location.href || '');
        const onPortal = url.indexOf('ssw.inf.br') !== -1;
        const hasLogin = !!document.querySelector('input[name="f1"]');
        const onCotacao = url.indexOf('ssw1608') !== -1 && document.querySelectorAll('input').length > 0;
        const pastLogin = onPortal && url.indexOf('ssw0422') === -1 && url.indexOf('ssw1608') === -1;
        const menu = onPortal && url.indexOf('menu') !== -1;
        const challenge = !!document.getElementById('challenge-container')
            || !!document.querySelector('script[src*="challenge.js"]')
            || !!document.querySelector('script[src*="awswaf.com"]');
        return {
            ready: onPortal && !challenge && (hasLogin || onCotacao || pastLogin || menu),
            challenge: challenge,
            url: url
        };
    })()"""

    def __init__(
        self,
        dominio: str,
        usuario: str,
        senha: str,
        cnpj_pagador: str = "",
        usar_cache: bool = True,
        headless: bool = True,
    ):
        super().__init__(nome="Eucatur")
        self.dominio = dominio
        self.usuario = usuario
        self.senha = senha
        self.cnpj_pagador = re.sub(r"\D", "", str(cnpj_pagador or ""))
        self.headless = headless
        self._browser = None
        self._context = None
        self._page = None
        self._playwright = None
        self._chrome_proc = None
        self._debug_port = 0
        self._profile_dir: str | None = None
        self._logged_in = False
        self.last_error: str | None = None

    @staticmethod
    def _chrome_launch_args(chrome_path: str, port: int, profile_dir: str, url: str, *, offscreen: bool) -> list[str]:
        """Chrome real, sem flag de automação, para o desafio da AWS WAF passar sozinho."""
        args = [
            chrome_path,
            f"--remote-debugging-port={int(port)}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--do-not-de-elevate",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--noerrdialogs",
        ]
        if offscreen:
            args.extend(["--window-position=-3000,-3000", "--window-size=900,760"])
        else:
            args.extend(["--window-position=200,80", "--window-size=980,760"])
        args.append(url)
        return args

    def _launch_chrome_limpo(self) -> None:
        import subprocess
        import tempfile

        from fretio.browser.chrome_locator import find_chrome
        from fretio.browser.process_guard import _find_free_port, browser_shutdown_requested

        if browser_shutdown_requested():
            raise RuntimeError("Encerramento do aplicativo em andamento; novos browsers estao bloqueados")
        chrome_path = find_chrome()
        port = _find_free_port()
        profile_dir = tempfile.mkdtemp(prefix="fretio_eucatur_")
        # Fora do Job Object do app: ele quebra o sandbox e a verificação de robô não conclui.
        proc = subprocess.Popen(
            self._chrome_launch_args(
                chrome_path,
                port,
                profile_dir,
                self.LOGIN_URL,
                offscreen=bool(self.headless),
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._chrome_proc = proc
        self._debug_port = port
        self._profile_dir = profile_dir
        logger.info("[%s] Chrome real aberto para a verificação automática de robô", self.nome)

    async def _esperar_porta_debug(self) -> None:
        import socket

        port = int(self._debug_port or 0)
        for _ in range(120):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    return
            except OSError:
                await asyncio.sleep(0.1)
        raise RuntimeError("Eucatur: Chrome não respondeu para a verificação automática de robô")

    async def _aguardar_portal_liberado(
        self,
        port: int,
        *,
        timeout_s: float | None = None,
        pausa_inicial: float = 2.0,
        cdp_eval=None,
    ) -> bool:
        """Espera o desafio JS da AWS WAF recarregar o portal, sem clique humano."""
        if cdp_eval is None:
            from fretio.browser.cdp_raw import cdp_eval as cdp_eval
        if pausa_inicial > 0:
            await asyncio.sleep(pausa_inicial)
        limite = self._WAF_TIMEOUT_S if timeout_s is None else timeout_s
        loops = max(1, int(limite / 0.5))
        for _ in range(loops):
            state = await cdp_eval(int(port), self._WAF_STATE_JS, host_hint="ssw.inf.br")
            if isinstance(state, dict) and state.get("ready"):
                logger.info("[%s] Verificação de robô concluída automaticamente", self.nome)
                return True
            await asyncio.sleep(0.5)
        return False

    async def _conectar_playwright(self) -> None:
        from playwright.async_api import async_playwright

        from fretio.browser.launcher import _ChromeBrowser
        from fretio.providers.provider_utils import apply_performance_route_filters

        port = int(self._debug_port or 0)
        proc = self._chrome_proc
        profile = self._profile_dir
        if not port or proc is None:
            raise RuntimeError("Eucatur: Chrome do portal TMS não está disponível")
        pw = await async_playwright().start()
        try:
            inner = await asyncio.wait_for(
                pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}"),
                timeout=15,
            )
        except Exception:
            try:
                await pw.stop()
            except Exception:
                pass
            raise
        self._browser = _ChromeBrowser(inner, proc, profile, pw)
        self._chrome_proc = None
        self._profile_dir = None
        self._playwright = None
        context = inner.contexts[0] if inner.contexts else await inner.new_context()
        self._context = context
        try:
            await apply_performance_route_filters(
                context,
                allow_domains=("awswaf.com", "tms.ssw.inf.br"),
            )
        except Exception:
            pass
        pages = list(context.pages)
        page = next((p for p in pages if "ssw.inf.br" in str(getattr(p, "url", "") or "")), None)
        self._page = page or (pages[0] if pages else await context.new_page())
        try:
            self._page.set_default_timeout(45000)
        except Exception:
            pass

    async def _pagina_em_desafio(self) -> bool:
        page = self._page
        if page is None:
            return False
        try:
            return bool(await page.evaluate(
                """() => !!(
                    document.getElementById('challenge-container')
                    || document.querySelector('script[src*="challenge.js"]')
                    || document.querySelector('script[src*="awswaf.com"]')
                )"""
            ))
        except Exception:
            return False

    async def _garantir_sem_desafio(self) -> None:
        """Se o TMS ainda estiver no interstitial, solta o Playwright até o token sair."""
        if not await self._pagina_em_desafio():
            return
        logger.info("[%s] Portal pediu verificação de robô; aguardando conclusão automática", self.nome)
        browser = self._browser
        detach = getattr(browser, "detach", None) if browser is not None else None
        if not callable(detach):
            port = int(self._debug_port or 0)
            if not port or not await self._aguardar_portal_liberado(port, pausa_inicial=0.5):
                raise RuntimeError("Eucatur: verificação automática de robô não concluiu no portal TMS")
            return
        proc, profile, port = await detach()
        self._browser = None
        self._context = None
        self._page = None
        self._chrome_proc = proc
        self._profile_dir = profile
        self._debug_port = port
        liberou = await self._aguardar_portal_liberado(int(port), pausa_inicial=0.5)
        await self._conectar_playwright()
        if not liberou:
            raise RuntimeError("Eucatur: verificação automática de robô não concluiu no portal TMS")

    async def _init_browser(self):
        """Abre o Chrome real, espera a verificação de robô e só então liga o Playwright."""
        if self._browser:
            try:
                conectado = bool(self._browser.is_connected())
            except Exception:
                conectado = False
            if conectado:
                return
            logger.warning(f"[{self.nome}] Browser desconectado, reinicializando...")
            await self.cleanup()

        self._launch_chrome_limpo()
        try:
            await self._esperar_porta_debug()
            liberou = await self._aguardar_portal_liberado(int(self._debug_port))
            await self._conectar_playwright()
            if not liberou:
                raise RuntimeError("Eucatur: verificação automática de robô não concluiu no portal TMS")
        except Exception:
            await self.cleanup()
            raise

    async def _token_recaptcha(self) -> str:
        page = self._page
        if page is None:
            return ""
        try:
            valor = await page.evaluate(
                """() => {
                    const el = document.querySelector('textarea[name="g-recaptcha-response"]');
                    return el && el.value ? String(el.value) : '';
                }"""
            )
        except Exception:
            return ""
        return str(valor or "")

    async def _ancora_recaptcha(self):
        """Caixa compacta do reCAPTCHA na tela de login. None se o portal não mostrou."""
        page = self._page
        if page is None:
            return None
        ancora = page.frame_locator("iframe[src*='api2/anchor']").locator("#recaptcha-anchor")
        try:
            if await ancora.count() > 0:
                return ancora
        except Exception:
            return None
        return None

    async def _aguardar_recaptcha(self, timeout_s: float | None = None) -> bool:
        """Marca o reCAPTCHA do login no Chrome real e espera o token, sem clique da pessoa."""
        if len(await self._token_recaptcha()) > 20:
            return True
        ancora = await self._ancora_recaptcha()
        if ancora is None:
            return True
        try:
            marcado = await ancora.get_attribute("aria-checked")
        except Exception:
            marcado = None
        if marcado != "true":
            try:
                await ancora.click(timeout=8000)
            except Exception as exc:
                logger.warning("[%s] Clique automático no reCAPTCHA não registrou: %s", self.nome, exc)
        limite = float(self._RECAPTCHA_TIMEOUT_S if timeout_s is None else timeout_s)
        try:
            await self._page.wait_for_function(
                "() => (document.querySelector('textarea[name=\"g-recaptcha-response\"]')?.value || '').length > 20",
                timeout=max(1, int(limite * 1000)),
            )
            logger.info("[%s] reCAPTCHA do login concluído automaticamente", self.nome)
            return True
        except PlaywrightTimeoutError:
            return False

    async def _aguardar_recaptcha_usuario(self) -> bool:
        from fretio.providers._win_taskbar import posicionar_janela_por_pagina

        if len(await self._token_recaptcha()) > 20:
            return True
        await self._page.evaluate("document.title = 'Fretio: confirme o reCAPTCHA da Eucatur'")
        mostrou = await posicionar_janela_por_pagina(
            self._page, left=200, top=80, width=980, height=760, bring_to_front=True
        )
        if not mostrou:
            return False
        try:
            await self._page.wait_for_function(
                "() => (document.querySelector('textarea[name=\"g-recaptcha-response\"]')?.value || '').length > 20",
                timeout=90000,
            )
            return True
        except PlaywrightTimeoutError:
            return False
        finally:
            await posicionar_janela_por_pagina(
                self._page, left=-3000, top=-3000, width=900, height=760
            )

    async def _login(self):
        """Faz login no portal SSW."""
        if self._logged_in:
            return
        try:
            logger.info(f"[{self.nome}] Fazendo login no SSW...")
            await self._page.goto(self.LOGIN_URL, wait_until='domcontentloaded', timeout=60000)
            await self._garantir_sem_desafio()
            try:
                await self._page.locator('input[name=f1]').wait_for(state="visible", timeout=20000)
            except Exception:
                await self._garantir_sem_desafio()
                await self._page.locator('input[name=f1]').wait_for(state="visible", timeout=15000)

            await self._page.locator('input[name=f1]').fill(self.dominio)
            await self._page.locator('input[name=f3]').fill(self.usuario)
            await self._page.locator('input[name=f4]').fill(self.senha)
            if await self._ancora_recaptcha() and not await self._aguardar_recaptcha_usuario():
                raise RuntimeError("Eucatur: reCAPTCHA exige confirmação no portal")
            await self._page.locator('a:has-text("►")').click()

            evento = await self._aguardar_evento_login()
            if evento == "captcha":
                if not await self._aguardar_recaptcha_usuario():
                    raise RuntimeError("Eucatur: reCAPTCHA exige confirmação no portal")
                if 'ssw0422' in self._page.url:
                    await self._page.locator('a:has-text("►")').click()
                    evento = await self._aguardar_evento_login(detectar_captcha=False)
                else:
                    evento = "ok"
            if evento != "ok":
                raise RuntimeError("Eucatur: portal não confirmou o login")

            logger.info(f"[{self.nome}] Login OK")
            self._logged_in = True
        except Exception as e:
            self.last_error = f"Erro no login: {e}"
            logger.error(f"[{self.nome}] {self.last_error}")
            raise

    async def _aguardar_evento_login(self, *, detectar_captcha: bool = True) -> str:
        url = self._page.url
        if 'ssw0422' not in url or 'menu' in url:
            return "ok"
        if detectar_captcha and await self._page.locator("iframe[src*='api2/anchor']").count():
            return "captcha"
        espera_login = asyncio.create_task(
            self._page.wait_for_url(lambda target: 'ssw0422' not in str(target) or 'menu' in str(target), timeout=20000)
        )
        eventos = {espera_login: "ok"}
        if detectar_captcha:
            espera_captcha = asyncio.create_task(
                self._page.locator("iframe[src*='api2/anchor']").wait_for(state="attached", timeout=20000)
            )
            eventos[espera_captcha] = "captcha"
        try:
            pendentes = set(eventos)
            while pendentes:
                prontos, pendentes = await asyncio.wait(
                    pendentes, return_when=asyncio.FIRST_COMPLETED
                )
                for pronto in prontos:
                    if not pronto.exception():
                        return eventos[pronto]
            return "sem_resposta"
        finally:
            for tarefa in eventos:
                if not tarefa.done():
                    tarefa.cancel()
            await asyncio.gather(*eventos, return_exceptions=True)

    async def pre_login(self):
        """Inicializa browser e faz login antecipadamente."""
        await self._init_browser()
        await self._login()

    @staticmethod
    def _is_safe_cleanup_error(exc: BaseException) -> bool:
        text = str(exc or "").lower()
        return isinstance(exc, (asyncio.CancelledError, TimeoutError, PlaywrightTimeoutError)) or any(
            token in text
            for token in (
                "target page, context or browser has been closed",
                "target closed",
                "browser has been closed",
                "context has been closed",
                "page has been closed",
                "playwright",
                "closed",
            )
        )

    @classmethod
    async def _cleanup_step(cls, label: str, close_call: Any, *, timeout_s: float = 5.0) -> None:
        try:
            await asyncio.wait_for(close_call(), timeout=timeout_s)
        except BaseException as exc:
            if cls._is_safe_cleanup_error(exc):
                logger.warning("[Eucatur] Cleanup ignorou %s: %s", label, exc)
                return
            logger.warning("[Eucatur] Cleanup ignorou falha em %s: %s", label, exc)

    async def cleanup(self):
        """Fecha recursos Playwright sem derrubar o async worker."""
        import shutil

        from fretio.browser.process_guard import _kill_proc

        page = self._page
        context = self._context
        browser = self._browser
        proc = self._chrome_proc
        profile = self._profile_dir
        try:
            if page is not None:
                try:
                    page_closed = bool(page.is_closed())
                except BaseException:
                    page_closed = True
                if not page_closed:
                    await self._cleanup_step("page.close", page.close)
            if context is not None:
                await self._cleanup_step("context.close", context.close)
            if browser is not None:
                await self._cleanup_step("browser.close", browser.close)
        finally:
            if proc is not None:
                try:
                    _kill_proc(proc)
                except Exception:
                    pass
            if profile:
                shutil.rmtree(profile, ignore_errors=True)
            self._browser = None
            self._context = None
            self._page = None
            self._playwright = None
            self._chrome_proc = None
            self._debug_port = 0
            self._profile_dir = None
            self._logged_in = False

    @staticmethod
    def _normalizar_cubagens_cm(cubagens: Optional[list[dict]]) -> list[dict]:
        validas: list[dict] = []
        if not isinstance(cubagens, list):
            return validas
        for row in cubagens:
            if not isinstance(row, dict):
                continue
            try:
                qtd = int(row.get("quantidade", 0) or 0)
                comp = int(row.get("comprimento_cm", 0) or 0)
                larg = int(row.get("largura_cm", 0) or 0)
                alt = int(row.get("altura_cm", 0) or 0)
            except Exception:
                continue
            if qtd <= 0 or comp <= 0 or larg <= 0 or alt <= 0:
                continue
            validas.append(
                {
                    "quantidade": qtd,
                    "comprimento_cm": comp,
                    "largura_cm": larg,
                    "altura_cm": alt,
                }
            )
        return validas

    async def _navegar_cotacao(self):
        """Navega para a tela de cotação (ssw1608)."""
        self._passo_atual = "navegando_cotacao"
        try:
            await self._page.goto(self.COTACAO_URL, wait_until='domcontentloaded', timeout=60000)
            await self._garantir_sem_desafio()
        except PlaywrightTimeoutError as exc:
            raise RuntimeError(
                "Eucatur: timeout de rede/portal ao abrir tela SSW de cotação (ssw1608)"
            ) from exc
        await self._page.wait_for_timeout(800)

        has_form = await self._page.locator('input').count()
        if has_form == 0:
            # Sessão pode ter expirado — tentar re-login
            logger.warning(f"[{self.nome}] Formulário não encontrado, tentando re-login...")
            self._logged_in = False
            await self._login()
            try:
                await self._page.goto(self.COTACAO_URL, wait_until='domcontentloaded', timeout=60000)
                await self._garantir_sem_desafio()
            except PlaywrightTimeoutError as exc:
                raise RuntimeError(
                    "Eucatur: timeout de rede/portal ao reabrir tela SSW de cotação (ssw1608)"
                ) from exc
            await self._page.wait_for_timeout(800)
            has_form = await self._page.locator('input').count()
            if has_form == 0:
                raise Exception("Formulário de cotação não carregou mesmo após re-login")

        logger.info(f"[{self.nome}] Tela de cotação carregada")

    async def _preencher_cotacao(self, origem: str, destino: str, peso: float, valor: float,
                                volumes: int = 1, cubagem_m3: float = 0.0,
                                comprimento_cm: int = 0, largura_cm: int = 0, altura_cm: int = 0,
                                cnpj_remetente: str = "", cnpj_destinatario: str = "",
                                cubagens: Optional[list[dict]] = None,
                                cnpj_pagador: str = "", tipo_frete: str = "1"):
        """Preenche o formulário de cotação SSW via JavaScript."""
        self._passo_atual = "preenchendo_formulario"
        page = self._page
        cnpj_pagador = (cnpj_pagador or self.cnpj_pagador).replace('.', '').replace('/', '').replace('-', '').strip()
        if len(cnpj_pagador) != 14:
            raise ValueError("cnpj_pagador é obrigatório para cotação Eucatur")

        cnpj_rem = cnpj_remetente.replace('.', '').replace('/', '').replace('-', '').strip()
        cnpj_dest = cnpj_destinatario.replace('.', '').replace('/', '').replace('-', '').strip()
        cep_orig = origem.replace('-', '').strip()
        cep_dest = destino.replace('-', '').strip()
        valor_fmt = f"{valor:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')
        peso_fmt = f"{peso:.3f}".replace('.', ',')
        cubagem_fmt = f"{cubagem_m3:.4f}".replace('.', ',') if cubagem_m3 > 0 else ""

        self._passo_atual = "preenchendo_campos_dinamicos"

        # Injetamos uma função inteligente que encontra os inputs por Evento (onchange/onblur), Label (div.texto) ou nome (fallback)
        await page.evaluate(f'''() => {{
            const setSSWField = (labelText, val, fallbackNames, callFuncName, rawCall) => {{
                let el = null;
                const inputs = Array.from(document.querySelectorAll('input, select'));
                
                // Busca por nome de função (onblur/onchange)
                if (callFuncName) {{
                    el = inputs.find(i => {{
                        const ob = i.getAttribute('onblur') || '';
                        const oc = i.getAttribute('onchange') || '';
                        return ob.includes(callFuncName + '(') || oc.includes(callFuncName + '(');
                    }});
                }}
                
                // Busca por Label visual
                if (!el && labelText) {{
                    const divs = Array.from(document.querySelectorAll('div.texto'));
                    const div = divs.find(d => d.innerText.trim().toUpperCase().includes(labelText.toUpperCase()));
                    if (div) {{
                        let next = div.nextElementSibling;
                        while(next && next.tagName !== 'INPUT' && next.tagName !== 'SELECT') {{
                            next = next.nextElementSibling;
                        }}
                        if (next && (next.tagName === 'INPUT' || next.tagName === 'SELECT')) el = next;
                    }}
                }}
                
                // Busca por Fallback
                if (!el && fallbackNames) {{
                    for(let n of fallbackNames) {{
                        el = document.querySelector(`[name="${{n}}"]`);
                        if (el) break;
                    }}
                }}

                if (el) {{
                    el.value = val;
                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                }}
                
                if (rawCall) {{
                    try {{ eval(rawCall); }} catch(e) {{}}
                }}
            }};

            // Preenche os campos cruciais com essa heurística imune à adição de novos campos!
            setSSWField('Pagador', '{cnpj_pagador}', ['cgc_pag', 'f2', 'f3'], 'pag', "if(typeof pag==='function') pag('{cnpj_pagador}');");
            setSSWField('CEP Orig', '{cep_orig}', ['cep_origem', 'f6', 'f7'], 'ce2', "if(typeof ce2==='function') ce2('{cep_orig}');");
            setSSWField('CEP Dest', '{cep_dest}', ['cep_destino', 'f8', 'f9'], 'cep', "if(typeof cep==='function') cep('{cep_dest}');");
            
            // CIF/FOB (1 ou 2)
            setSSWField('Frete', '{tipo_frete}', ['tp_frete', 'f9', 'f10'], 'f_c', "if(typeof f_c==='function') f_c('{tipo_frete}');");
            
            // Flags
            setSSWField('Coletar', 'S', ['coletar', 'f10', 'f11'], null, null);
            setSSWField('Contribuinte', 'S', ['contribuinte', 'f13', 'f14'], null, null);
            setSSWField('Entrega Dif', 'N', ['ent_dif', 'f14', 'f15'], null, null);
            setSSWField('Mercadoria', '001', ['tp_merc', 'f4', 'f5'], null, null);
            
            // Remetente (cgc_rem)
            setSSWField('Remetente', '{cnpj_rem}', ['cgc_rem'], null, "if(typeof cgc==='function') cgc('rem');");
            
            // Destinatário
            if ('{cnpj_dest}'.length === 14) {{
                setSSWField('Destinatário', '{cnpj_dest}', ['cgc_dest', 'f12', 'f13'], null, "if(typeof cgc==='function') cgc('des');");
            }}

            // Valores de carga
            setSSWField('Valor NF', '{valor_fmt}', ['vlr_merc', 'f15', 'f16'], null, null); // Usar 'Valor NF' evita achar 'Valor Adicional'
            setSSWField('Volumes', '{volumes}', ['qtde_vol', 'f16', 'f17'], null, null);
            setSSWField('Peso', '{peso_fmt}', ['peso', 'f18', 'f19'], null, null);
            setSSWField('Pares', '', ['qtde_pares', 'f17', 'f18'], null, null); // limpa pares

            if ('{cubagem_fmt}') {{
                setSSWField('M3', '{cubagem_fmt}', ['cubagem', 'cubagem_m3', 'f20', 'f21'], null, null);
            }}
        }}''')
        await page.wait_for_timeout(500)

        # Preencher cubagem por volume (campos cuba1..cuba11) somente quando couber.
        # Acima disso o SSW aceita a cubagem total já informada no campo de m³.
        cubagens_validas = self._normalizar_cubagens_cm(cubagens)
        cuba_values: list[str] = []
        for cub in cubagens_validas:
            for _ in range(int(cub["quantidade"])):
                cuba_values.append(
                    f'{int(cub["comprimento_cm"])}x{int(cub["largura_cm"])}x{int(cub["altura_cm"])}'
                )
        if len(cuba_values) <= 11:
            for i, cuba_value in enumerate(cuba_values, start=1):
                await page.evaluate(f'''() => {{
                    const el = document.querySelector('input[name=cuba{i}]');
                    if (el) el.value = '{cuba_value}';
                }}''')
            logger.info(f"[{self.nome}] Preencheu {len(cuba_values)} campos cuba individuais")
        else:
            logger.info(
                f"[{self.nome}] {len(cuba_values)} volumes > 11 campos cuba, "
                "usando apenas cubagem m³ total"
            )

        # Reaplica f15 no final, pois alguns scripts do SSW podem limpar/reformatar o campo.
        await page.evaluate(
            """(valorNf) => {
                const el = document.querySelector("input[name='f15']");
                if (!el) return;
                el.value = valorNf;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
            }""",
            valor_fmt,
        )

        await page.wait_for_timeout(500)

        # Verificar campos preenchidos - scan completo de todos os inputs
        form_check = await page.evaluate('''() => {
            const result = {};
            document.querySelectorAll('input').forEach(el => {
                if (el.name) result[el.name] = el.value || '';
            });
            return result;
        }''')
        logger.info(
            f"[{self.nome}] Formulário: {cep_orig} → {cep_dest}, peso={peso}kg, "
            f"cubagem={cubagem_m3:.4f}m³, {volumes}vol, linhas_cubagem={len(cubagens_validas)}, "
            f"coletar=S, R${valor}"
        )
        campos_seguros = re.sub(r"(?<!\d)\d{11,14}(?!\d)", "***", str(form_check))
        logger.info(f"[{self.nome}] Campos SSW: {campos_seguros}")

    async def _submeter_e_extrair(self) -> Optional[Cotacao]:
        """Submete a cotação e extrai o resultado."""
        page = self._page

        # Capturar resposta XML do submit
        xml_responses = []
        resposta_pronta = asyncio.Event()
        self._response_signals = []

        async def capture_response(response):
            url = response.url.lower()
            if 'ssw' in url or 'cotac' in url or 'frete' in url:
                try:
                    body = await response.text()
                    xml_responses.append(body)
                    tags = sorted(set(re.findall(r'<([A-Za-z][\w:-]*)\b', body)))
                    message_match = re.search(r'<mensagem>(.*?)</mensagem>', body, re.IGNORECASE | re.DOTALL)
                    message = re.sub(r'<[^>]+>', ' ', message_match.group(1)) if message_match else ''
                    message = re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+', '[EMAIL]', message)
                    message = re.sub(r'\d', '*', message).strip()[:120]
                    self._response_signals.append({
                        "status": response.status,
                        "length": len(body),
                        "tags": tags[:20],
                        "has_error": bool(re.search(r'<erro>[^<]+</erro>', body, re.IGNORECASE)),
                        "message": message,
                    })
                    self._response_signals = self._response_signals[-20:]
                    rejeicao = bool(re.search(
                        r'<mensagem>[^<]*(?:deve|obrigat|inv[aá]lid|incorret|erro|n[aã]o|sem\s)',
                        body, re.IGNORECASE,
                    ))
                    if rejeicao or re.search(r'<(?:erro|vlr_frete|valor_frete|total_frete|nro_cotacao)>', body, re.IGNORECASE):
                        resposta_pronta.set()
                except Exception:
                    pass

        handler = lambda r: __import__('asyncio').ensure_future(capture_response(r))
        page.on('response', handler)

        try:
            return await self._submeter_e_extrair_inner(page, xml_responses, resposta_pronta)
        finally:
            page.remove_listener('response', handler)

    async def _submeter_e_extrair_inner(self, page, xml_responses, resposta_pronta) -> Optional[Cotacao]:
        # Submit via sim()
        if not await page.evaluate('() => typeof sim === "function"'):
            raise RuntimeError("Eucatur: função de envio da cotação não carregou")
        await page.evaluate('() => sim()')

        espera_valor = asyncio.create_task(page.wait_for_function('''() => {
            const names = ['vlr_frete', 'valor_frete', 'total_frete', 'vlr_total_frete'];
            return names.some(name => {
                const value = document.querySelector(`input[name="${name}"]`)?.value?.trim();
                return value && value !== '0,00';
            });
        }''', timeout=25000))
        espera_resposta = asyncio.create_task(resposta_pronta.wait())
        try:
            await asyncio.wait(
                {espera_valor, espera_resposta}, timeout=25,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for tarefa in (espera_valor, espera_resposta):
                if not tarefa.done():
                    tarefa.cancel()
            await asyncio.gather(espera_valor, espera_resposta, return_exceptions=True)

        results = await page.evaluate('''() => {
                const result = {};
                document.querySelectorAll('input').forEach(el => {
                    if (el.name) result[el.name] = el.value || '';
                });
                return result;
            }''')

        resultado_seguro = re.sub(r"(?<!\d)\d{11,14}(?!\d)", "***", str(results))
        logger.info(f"[{self.nome}] Campos resultado DOM: {resultado_seguro}")

        for xml in xml_responses:
            message_match = re.search(r'<mensagem>(.*?)</mensagem>', xml, re.IGNORECASE | re.DOTALL)
            if not message_match:
                continue
            message = re.sub(r'<[^>]+>', ' ', message_match.group(1))
            message = re.sub(r'\s+', ' ', message).strip()
            if re.search(r'(deve|obrigat|inv[aá]lid|incorret|erro|n[aã]o|sem\s)', message, re.IGNORECASE):
                message = re.sub(r'(?<!\d)\d{11,14}(?!\d)', '[CNPJ]', message)
                message = re.sub(r'(?<!\d)\d{5}-?\d{3}(?!\d)', '[CEP]', message)
                self.last_error = f"Eucatur: {message[:180]}"
                return None

        # Verificar erros na resposta XML
        erro = None
        erro_msg = None
        for xml in xml_responses:
            erro_match = re.search(r'<erro>([^<]+)</erro>', xml)
            msg_match = re.search(r'<mensagem>(.*?)</mensagem>', xml, re.DOTALL)
            if erro_match and erro_match.group(1) != '':
                erro = erro_match.group(1)
                msg = msg_match.group(1) if msg_match else ''
                # Decodificar entidades HTML
                msg = msg.replace('&amp;nbsp;', ' ').replace('&amp;', '&')
                msg = re.sub(r'&\w+;', ' ', msg).replace('<br>', ' ').strip()
                msg = re.sub(r'<[^>]+>', '', msg).strip()
                erro_msg = msg
                logger.warning(f"[{self.nome}] Aviso SSW: {erro} - {msg}")

        # Se SSW retornou erro de rota não atendida, descartar cotação
        restricao_risco = None
        if erro and 'ERRO' in erro.upper():
            # "area de risco" e aviso, nao rejeicao
            if 'risco' in (erro_msg or '').lower():
                restricao_risco = erro_msg
                logger.info(f"[{self.nome}] Aviso de risco (nao fatal): {erro_msg}")
            else:
                self.last_error = "Rota não atendida pela transportadora"
                logger.info(f"[{self.nome}] {self.last_error} (SSW: {erro_msg})")
                return None

        vlr_frete_str = (results.get('vlr_frete', '') or results.get('vlr_total', '') or
                        results.get('valor_frete', '') or results.get('total_geral', '') or
                        results.get('total_frete', ''))
        nro_cotacao = results.get('nro_cotacao', '') or results.get('nr_cotacao', '')
        prazo_str = results.get('prazo', '')

        # Fallback: extrair valor do frete da resposta XML se DOM não retornou
        if (not vlr_frete_str or vlr_frete_str == '0,00') and xml_responses:
            for xml in xml_responses:
                for tag in ('vlr_frete', 'vlr_total', 'valor_frete', 'total_frete', 'vlr_total_frete',
                            'total_geral', 'vlr_total_geral', 'vlr_coleta', 'frt_valor'):
                    m_vlr = re.search(rf'<{tag}>([^<]+)</{tag}>', xml)
                    if m_vlr and m_vlr.group(1).strip() and m_vlr.group(1).strip() != '0,00':
                        vlr_frete_str = m_vlr.group(1).strip()
                        logger.info(f"[{self.nome}] vlr_frete extraído do XML tag <{tag}>: {vlr_frete_str}")
                        break
                if vlr_frete_str and vlr_frete_str != '0,00':
                    break
                if not nro_cotacao:
                    m_nro = re.search(r'<nro_cotacao>([^<]+)</nro_cotacao>', xml)
                    if m_nro:
                        nro_cotacao = m_nro.group(1).strip()
                if not prazo_str:
                    m_prazo = re.search(r'<prazo>([^<]+)</prazo>', xml)
                    if m_prazo:
                        prazo_str = m_prazo.group(1).strip()

        if not vlr_frete_str or vlr_frete_str == '0,00':
            self.last_error = "Portal da Eucatur não retornou valor de frete"
            logger.warning("[%s] %s", self.nome, self.last_error)
            return None

        # Parse valor do frete
        try:
            valor_frete = float(vlr_frete_str.replace('.', '').replace(',', '.'))
        except ValueError:
            self.last_error = f"Erro ao parsear valor: {vlr_frete_str}"
            logger.error(f"[{self.nome}] {self.last_error}")
            return None

        # Parse prazo (formato DD/MM/YY)
        prazo_dias = 0
        if prazo_str:
            try:
                data_entrega = datetime.strptime(prazo_str, "%d/%m/%y")
                prazo_dias = (data_entrega - datetime.now()).days
                if prazo_dias < 0:
                    prazo_dias = 0
            except ValueError:
                logger.warning(f"[{self.nome}] Prazo não parseável: {prazo_str}")

        restricoes = restricao_risco

        cotacao = Cotacao(
            transportadora=self.nome,
            prazo_dias=prazo_dias,
            valor_frete=valor_frete,
            restricoes=restricoes,
        )
        logger.info(f"[{self.nome}] Cotação #{nro_cotacao}: R$ {valor_frete:.2f}, {prazo_dias} dias")
        return cotacao

    async def coteir(self, origem: str, destino: str, peso: float, valor: float,
                    volumes: int = 1, cubagem_m3: float = 0.0,
                    comprimento_cm: int = 0, largura_cm: int = 0, altura_cm: int = 0,
                    cnpj_remetente: str = "", cnpj_destinatario: str = "",
                    cubagens: Optional[list[dict]] = None,
                    cnpj_pagador: str = "", tipo_frete: str = "1") -> Optional[Cotacao]:
        """Realiza cotação de frete via portal SSW Eucatur."""
        self.last_error = None
        try:
            try:
                cubagem_m3 = float(cubagem_m3 or 0.0)
            except Exception:
                cubagem_m3 = 0.0
            if cubagem_m3 <= 0:
                self.last_error = _CUBAGEM_AUSENTE_MSG
                logger.error(f"[{self.nome}] {self.last_error}")
                return None

            cubagens_cm = self._normalizar_cubagens_cm(cubagens)
            if cubagens_cm:
                soma = sum(int(c["quantidade"]) for c in cubagens_cm)
                if int(volumes or 0) > 0 and int(volumes) != soma:
                    logger.error(
                        f"[{self.nome}] Cotação bloqueada: VOL ({volumes}) diverge da soma das cubagens ({soma})"
                    )
                    return None
                volumes = soma
            elif volumes > 0 and comprimento_cm > 0 and largura_cm > 0 and altura_cm > 0:
                cubagens_cm = [
                    {
                        "quantidade": int(volumes),
                        "comprimento_cm": int(comprimento_cm),
                        "largura_cm": int(largura_cm),
                        "altura_cm": int(altura_cm),
                    }
                ]
            elif cubagem_m3 > 0:
                cubagens_cm = []
            else:
                logger.error(
                    f"[{self.nome}] Cotação bloqueada: cubagens reais ausentes/inválidas "
                    f"(volumes={volumes}, dims_cm={comprimento_cm}x{largura_cm}x{altura_cm})"
                )
                return None

            await self._init_browser()
            await self._login()
            # A aba do login segue para a cotação. Fechar a única aba encerra o Chrome.
            await self._navegar_cotacao()
            await self._preencher_cotacao(origem, destino, peso, valor, volumes, cubagem_m3,
                                         comprimento_cm, largura_cm, altura_cm,
                                         cnpj_remetente, cnpj_destinatario,
                                         cubagens_cm, cnpj_pagador, tipo_frete)
            return await self._submeter_e_extrair()
        except Exception as e:
            self.last_error = f"Erro na cotação: {e}"
            logger.error(f"[{self.nome}] {self.last_error}")
            return None

    async def cotar(self, request: QuoteRequest) -> QuoteResponse:
        return await super().cotar(request)
