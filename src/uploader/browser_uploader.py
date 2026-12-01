"""Fluxos de agendamento pela interface de cada Studio."""

from calendar import month_abbr, month_name
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
import re
from time import monotonic, sleep
from typing import Self
from unicodedata import normalize
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from loguru import logger
from playwright.sync_api import BrowserContext, Error, Locator, Page, TimeoutError as PlaywrightTimeout, sync_playwright

from src.uploader.publication import PlatformUnavailable, UploadError, description_for
from src.uploader.schedule import PUBLICATION_TIMEZONE
from src.uploader.scheduler import Destination, ReadyClip
from src.utils.paths import PROFILES_DIR, STATE_DIR

STUDIOS: dict[Destination, str] = {
    "youtube": "https://studio.youtube.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}
BROWSER_PROFILE = PROFILES_DIR / "browser_profile"
SCHEDULE = re.compile(r"^(?:Schedule|Agendar|Programar)$", re.I)
CONFIRMED = re.compile(
    r"^(?:Video scheduled|Your video (?:has been|is) scheduled(?: successfully)?|"
    r"Video scheduled successfully|Scheduled successfully|Vídeo (?:agendado|programado)(?: com sucesso)?|"
    r"(?:Seu )?Vídeo foi (?:agendado|programado)(?: com sucesso)?|(?:Agendado|Programado) com sucesso)[.!]?$", re.I,
)
CONFIRM_DIALOG = re.compile(r"^(?:Schedule (?:this |your )?(?:video|post)|(?:Agendar|Programar) (?:vídeo|publicação))[?]?$", re.I)
SAO_PAULO = re.compile(r"s[aã]o paulo|bras[ií]lia|(?:GMT|UTC)\s*[-−]0?3(?::?00)?\b", re.I)
OTHER_ZONE = re.compile(r"(?:GMT|UTC)\s*[+\-−]\s*\d|Pacific|Eastern|Los Angeles", re.I)
MONTH_PT = ("janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho",
            "agosto", "setembro", "outubro", "novembro", "dezembro")
TIMEOUT = 12_000
UPLOAD_TIMEOUT = 300_000


def _login_redirect(address: str) -> bool:
    location = urlsplit(address)
    return location.hostname == "accounts.google.com" or "/login" in location.path.casefold()


def _studio_blocker(platform: Destination, address: str, status: int | None) -> str | None:
    location = urlsplit(address)
    host, path = location.hostname, location.path.casefold()
    if _login_redirect(address) or status == 401:
        return "O Studio pediu autenticação. Use Abrir login no navegador e entre na conta."
    if status == 403:
        return "O Studio recusou o acesso (HTTP 403). Confira a conta e as permissões de envio."
    if status == 429:
        return "O Studio limitou o acesso (HTTP 429). Aguarde antes de tentar novamente."
    if status is not None and status >= 400:
        return f"O Studio respondeu HTTP {status}. Abra a plataforma no perfil do painel e confira a página."
    if host != urlsplit(STUDIOS[platform]).hostname:
        return "O navegador saiu do Studio. Use Abrir login no navegador e confira a conta."
    if platform == "tiktok" and path.rstrip("/") != "/tiktokstudio/upload":
        return "O TikTok abriu outra página. Confira se a conta consegue acessar o upload no TikTok Studio."
    return None


def _navigation_error(error: Error) -> PlatformUnavailable:
    if isinstance(error, PlaywrightTimeout):
        return PlatformUnavailable("O Studio excedeu o tempo de navegação. Confira a conexão e use Verificar sessões.")
    match = re.search(r"\b(?:net::)?ERR_[A-Z0-9_]+\b", str(error))
    detail = f" ({match[0]})" if match else ""
    return PlatformUnavailable(f"Falha ao abrir o Studio{detail}. Use Verificar sessões.")


def _pick(*choices: Locator, label: str, timeout: int = TIMEOUT, attached: bool = False) -> Locator:
    deadline = monotonic() + timeout / 1000
    while True:
        for choice in choices:
            matches = [choice.nth(index) for index in range(choice.count())]
            candidates = matches if attached else [item for item in matches if item.is_visible()]
            if len(candidates) == 1:
                return candidates[0]
        if monotonic() >= deadline:
            raise UploadError(f"Controle de {label} não encontrado de forma inequívoca.")
        sleep(0.15)


def _label(locator: Locator) -> str:
    return locator.input_value(timeout=TIMEOUT) if locator.evaluate(
        "(el) => el instanceof HTMLInputElement"
    ) else locator.inner_text(timeout=TIMEOUT)


def _flatten(value: str) -> str:
    return " ".join(normalize("NFKD", value).encode("ascii", "ignore").decode().casefold().split())


def _date_forms(slot: datetime) -> tuple[str, ...]:
    month = slot.month
    return (
        slot.date().isoformat(), slot.strftime("%m/%d/%Y"), f"{month}/{slot.day}/{slot.year}",
        slot.strftime("%m/%d/%y"), f"{month_abbr[month]} {slot.day}, {slot.year}",
        f"{month_name[month]} {slot.day}, {slot.year}", f"{slot.day} de {MONTH_PT[month]} de {slot.year}",
        f"{slot.day} de {MONTH_PT[month][:3]}. de {slot.year}",
    )


def _time_forms(slot: datetime) -> tuple[str, ...]:
    hour = slot.hour % 12 or 12
    suffix = "AM" if slot.hour < 12 else "PM"
    return slot.strftime("%H:%M"), f"{slot.hour}:{slot.minute:02d}", f"{hour}:{slot.minute:02d} {suffix}"


def _matches(value: str, forms: tuple[str, ...]) -> bool:
    return _flatten(value) in {_flatten(form) for form in forms}


def _fill_verified(field: Locator, text: str, label: str) -> None:
    field.fill(text, timeout=TIMEOUT)
    field.press("Tab", timeout=TIMEOUT)
    if " ".join(_label(field).split()) != " ".join(text.split()):
        raise UploadError(f"O Studio não manteve {label} preenchido.")


def _submit(page: Page, button: Locator, slot: datetime, platform: Destination) -> str | None:
    if slot <= datetime.now(PUBLICATION_TIMEZONE) + timedelta(minutes=15 if platform == "tiktok" else 1):
        raise UploadError("O horário ficou próximo demais enquanto o vídeo era transferido.")
    if not SCHEDULE.fullmatch(button.inner_text(timeout=TIMEOUT).strip()):
        raise UploadError("O botão final não confirma um agendamento.")
    success = page.get_by_text(CONFIRMED).filter(visible=True)
    if success.count():
        raise UploadError("Já havia uma mensagem de confirmação no Studio antes do agendamento.")
    button.click(timeout=UPLOAD_TIMEOUT)
    modal = page.get_by_role("dialog").filter(has=page.get_by_role("heading", name=CONFIRM_DIALOG))
    deadline = monotonic() + 60
    clicked_confirmation = False
    while not success.count():
        if not clicked_confirmation and modal.count() == 1 and modal.is_visible():
            confirm = _pick(modal.get_by_role("button", name=SCHEDULE), label="confirmação final do agendamento")
            confirm.click(timeout=TIMEOUT)
            clicked_confirmation = True
        if monotonic() >= deadline:
            raise UploadError("O Studio não confirmou o agendamento. Confira o conteúdo remoto.")
        sleep(0.15)
    confirmed = success.first
    dialog = confirmed.locator("xpath=ancestor::*[@role='dialog' or self::ytcp-video-share-dialog][1]")
    if dialog.count() == 1:
        for link in dialog.get_by_role("link").all():
            href = link.get_attribute("href")
            if href and urlsplit(href).hostname in {"youtu.be", "www.youtube.com", "studio.youtube.com", "www.tiktok.com"}:
                return href
    return None


def _youtube_timezone(page: Page, picker: Locator) -> None:
    options = picker.locator("#timezone-trigger, #time-zone-trigger, #timezone-dropdown, #timezone-select, "
                             "[id*='time-zone' i][aria-haspopup], [id*='timezone' i][aria-haspopup]")
    visible = [option for option in options.all() if option.is_visible()]
    if not visible:
        if OTHER_ZONE.search(picker.inner_text(timeout=TIMEOUT)) and not SAO_PAULO.search(
            picker.inner_text(timeout=TIMEOUT)
        ):
            raise UploadError("O YouTube mostrou um fuso diferente e o seletor não foi reconhecido.")
        return
    if len(visible) != 1:
        raise UploadError("O seletor de fuso do YouTube está ambíguo.")
    selector = visible[0]
    if SAO_PAULO.search(_label(selector)):
        return
    selector.click(timeout=TIMEOUT)
    option_text = re.compile(r"s[aã]o paulo|bras[ií]lia", re.I)
    target = _pick(page.get_by_role("option", name=option_text),
                   page.locator("tp-yt-paper-item, ytcp-text-dropdown-item").filter(has_text=option_text),
                   page.get_by_role("option", name=SAO_PAULO),
                   label="fuso de São Paulo no YouTube")
    target.click(timeout=TIMEOUT)
    if not SAO_PAULO.search(_label(selector)):
        raise UploadError("O fuso selecionado no YouTube não pôde ser conferido.")


def _youtube_date(page: Page, picker: Locator, slot: datetime) -> None:
    forms = _date_forms(slot)
    native = picker.locator("input[type=date]:visible")
    if native.count() == 1:
        _fill_verified(native, forms[0], "a data")
        return
    trigger = _pick(picker.locator("#datepicker-trigger"), picker.get_by_role("button", name=re.compile(r"Choose date|Escolher data", re.I)),
                    label="seletor da data do YouTube")
    if _matches(_label(trigger), forms):
        return
    trigger.click(timeout=TIMEOUT)
    field = _pick(page.locator("ytcp-date-picker tp-yt-paper-dialog input"),
                  page.get_by_role("dialog").get_by_role("textbox", name=re.compile(r"Date|Data", re.I)),
                  label="data do YouTube")
    seed = field.input_value(timeout=TIMEOUT)
    date_text = forms[0] if re.fullmatch(r"\d{4}-\d\d-\d\d", seed) else forms[4]
    field.fill(date_text, timeout=TIMEOUT)
    field.press("Enter", timeout=TIMEOUT)
    if not _matches(_label(trigger), forms):
        raise UploadError("A data escolhida no YouTube não pôde ser conferida.")


def _youtube_time(page: Page, picker: Locator, slot: datetime) -> None:
    forms = _time_forms(slot)
    field = _pick(picker.locator("input[type=time]"),
                  picker.locator("ytcp-time-of-day-picker input, #time-of-day-trigger input"),
                  picker.locator("ytcp-form-input-container input"),
                  label="horário do YouTube")
    initial = field.input_value(timeout=TIMEOUT)
    if _matches(initial, forms):
        return
    if field.get_attribute("readonly") is None and field.is_editable():
        value = forms[2] if re.search(r"\b[AP]M\b", initial, re.I) else forms[0]
        field.fill(value, timeout=TIMEOUT)
        field.press("Tab", timeout=TIMEOUT)
    else:
        field.click(timeout=TIMEOUT)
        label = re.compile(r"^(?:" + "|".join(re.escape(form) for form in forms) + r")$", re.I)
        option = _pick(page.get_by_role("option", name=label),
                       page.locator("tp-yt-paper-item").filter(has_text=label), label="horário da lista do YouTube")
        option.click(timeout=TIMEOUT)
    if not _matches(field.input_value(timeout=TIMEOUT), forms):
        raise UploadError("O horário escolhido no YouTube não pôde ser conferido.")


def _tiktok_date(page: Page, field: Locator, slot: datetime) -> None:
    iso = slot.date().isoformat()
    if field.input_value(timeout=TIMEOUT) == iso:
        return
    if field.get_attribute("readonly") is None:
        _fill_verified(field, iso, "a data")
        return
    field.click(timeout=TIMEOUT)
    calendar = _pick(page.locator(".calendar-wrapper"), label="calendário do TikTok")
    month_labels = {name.lower(): month for month in range(1, 13)
                    for name in (month_name[month], month_abbr[month], MONTH_PT[month - 1])}
    for _ in range(4):
        month = month_labels.get(_flatten(calendar.locator(".month-title").inner_text(timeout=TIMEOUT)).rstrip("."))
        year = calendar.locator(".year-title").inner_text(timeout=TIMEOUT).strip()
        if not month or not year.isdigit():
            raise UploadError("Mês ou ano do calendário do TikTok não reconhecido.")
        current, target = int(year) * 12 + month, slot.year * 12 + slot.month
        if current == target:
            day = _pick(calendar.locator("span.day.valid").get_by_text(str(slot.day), exact=True),
                        calendar.locator("span.day.valid").filter(has_text=re.compile(rf"^{slot.day}$")),
                        label="dia do TikTok")
            day.click(timeout=TIMEOUT)
            if field.input_value(timeout=TIMEOUT) != iso:
                raise UploadError("A data escolhida no TikTok não pôde ser conferida.")
            return
        arrows = calendar.locator(".month-header-wrapper .arrow:visible")
        if arrows.count() != 2:
            raise UploadError("Navegação do calendário do TikTok não reconhecida.")
        arrows.nth(int(target > current)).click(timeout=TIMEOUT)
    raise UploadError("O calendário do TikTok não chegou ao mês solicitado.")


def _tiktok_time(page: Page, field: Locator, slot: datetime) -> None:
    value = slot.strftime("%H:%M")
    if field.input_value(timeout=TIMEOUT) == value:
        return
    if field.get_attribute("readonly") is None:
        _fill_verified(field, value, "o horário")
        return
    field.click(timeout=TIMEOUT)
    popup = _pick(page.locator(".tiktok-timepicker-time-picker-container:not(.tiktok-timepicker-invisible)"),
                  label="seletor de horário do TikTok")
    columns = popup.locator(".tiktok-timepicker-time-scroll-container")
    if columns.count() != 2:
        raise UploadError("As duas colunas de horário do TikTok não foram reconhecidas.")
    for index, part in enumerate(value.split(":")):
        option = _pick(columns.nth(index).locator(".tiktok-timepicker-option-item").filter(
            has_text=re.compile(rf"^\s*{part}\s*$")
        ), label="opção do horário do TikTok")
        option.click(timeout=TIMEOUT)
    if field.input_value(timeout=TIMEOUT) != value:
        raise UploadError("O horário escolhido no TikTok não pôde ser conferido.")
    field.press("Tab", timeout=TIMEOUT)


def _youtube_create(page: Page) -> Locator:
    return _pick(page.locator("#create-icon"), page.get_by_role("button", name=re.compile(r"^(Create|Criar)$", re.I)),
                 label="menu Criar do YouTube")


def _tiktok_file(page: Page) -> Locator:
    try:
        return _pick(page.locator('input[type=file][accept*="video"]'), page.locator("input[type=file]"),
                     label="arquivo do TikTok", attached=True)
    except UploadError:
        # O TikTok pode pedir login depois de hidratar a página de upload.
        _require_studio_access(page, "tiktok")
        sign_in = re.compile(r"^(Log in(?: to TikTok)?|Sign in|Entrar(?: no TikTok)?|Fazer login)$", re.I)
        if (page.get_by_role("button", name=sign_in).filter(visible=True).count()
            or page.get_by_role("heading", name=sign_in).filter(visible=True).count()):
            raise PlatformUnavailable("O TikTok pediu login. Entre na conta pela janela do Cadim.") from None
        raise


def _require_studio_access(page: Page, platform: Destination, status: int | None = None) -> None:
    if problem := _studio_blocker(platform, page.url, status):
        raise PlatformUnavailable(problem)
    if page.locator('iframe[src*="captcha"]:visible, input[type=password]:visible').count():
        raise PlatformUnavailable("O Studio pediu login ou verificação. Conclua-a na janela de login do painel.")


def _open_studio(page: Page, platform: Destination) -> None:
    try:
        response = page.goto(STUDIOS[platform], wait_until="domcontentloaded")
    except Error as error:
        if _login_redirect(page.url):
            _require_studio_access(page, platform)
        raise _navigation_error(error) from error
    _require_studio_access(page, platform, response.status if response is not None else None)
    if page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone") != PUBLICATION_TIMEZONE.key:
        raise PlatformUnavailable("O navegador não aplicou o fuso America/Sao_Paulo.")


def _youtube(page: Page, clip: ReadyClip, slot: datetime, begin: Callable[[], None], audience: bool) -> str | None:
    create = _youtube_create(page)
    create.click(timeout=TIMEOUT)
    upload = _pick(page.locator("#text-item-0").filter(has_text=re.compile(r"Upload videos|Enviar v[ií]deos", re.I)),
                   page.get_by_text(re.compile(r"^(Upload videos|Enviar v[ií]deos)$", re.I)),
                   label="Enviar vídeos do YouTube")
    upload.click(timeout=TIMEOUT)
    dialog = page.locator("ytcp-uploads-dialog")
    file = _pick(dialog.locator("input[type=file]"), label="arquivo do YouTube", attached=True)
    begin()
    file.set_input_files(str(clip.media), timeout=TIMEOUT)
    title = _pick(dialog.locator("#title-textarea #textbox"), dialog.get_by_role("textbox", name=re.compile(r"Title|T[ií]tulo", re.I)),
                  label="título", timeout=UPLOAD_TIMEOUT)
    description = _pick(dialog.locator("#description-textarea #textbox"),
                        dialog.get_by_role("textbox", name=re.compile(r"Description|Descri", re.I)), label="descrição")
    _fill_verified(title, clip.publication_title, "o título")
    _fill_verified(description, description_for(clip), "a descrição")
    name = "VIDEO_MADE_FOR_KIDS_MFK" if audience else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
    audience_text = re.compile(
        r"^(Yes, it's made for kids|Sim, [ée] conte[uú]do para crian[cç]as)$" if audience
        else r"^(No, it's not made for kids|N[aã]o, n[aã]o [ée] conte[uú]do para crian[cç]as)$", re.I
    )
    radio = _pick(dialog.locator(f'[name="{name}"]'), dialog.get_by_role("radio", name=audience_text), label="público do YouTube")
    radio.click(timeout=TIMEOUT)
    if radio.get_attribute("aria-checked") != "true" and not (
        radio.evaluate("(el) => el instanceof HTMLInputElement && el.checked")
    ):
        raise UploadError("A definição de público do YouTube não pôde ser conferida.")
    for _ in range(3):
        _pick(dialog.locator("#next-button"), dialog.get_by_role("button", name=re.compile(r"^(Next|Pr[oó]ximo|Avan[cç]ar)$", re.I)),
              label="avançar no YouTube").click(timeout=TIMEOUT)
    schedule = _pick(dialog.locator('[name="SCHEDULE"]'), dialog.locator("#schedule-radio-button"),
                     dialog.get_by_role("radio", name=SCHEDULE), dialog.get_by_role("button", name=SCHEDULE),
                     label="visibilidade Agendar do YouTube")
    schedule.click(timeout=TIMEOUT)
    picker = _pick(dialog.locator("ytcp-datetime-picker"), label="data e hora do YouTube")
    _youtube_timezone(page, picker)
    _youtube_date(page, picker, slot)
    _youtube_time(page, picker, slot)
    submit = _pick(dialog.locator("#done-button").filter(has_text=SCHEDULE),
                   dialog.get_by_role("button", name=SCHEDULE), label="botão Agendar do YouTube")
    return _submit(page, submit, slot, "youtube")


def _tiktok(page: Page, clip: ReadyClip, slot: datetime, begin: Callable[[], None]) -> str | None:
    file = _tiktok_file(page)
    begin()
    file.set_input_files(str(clip.media), timeout=TIMEOUT)
    editor = _pick(page.locator('div[data-e2e="video_caption"] [contenteditable=true]'),
                   page.locator('div[contenteditable=true][role=combobox], .public-DraftEditor-content[contenteditable=true]'),
                   page.get_by_role("textbox", name=re.compile(r"Caption|Description|Legenda|Descri", re.I)),
                   label="legenda do TikTok", timeout=UPLOAD_TIMEOUT)
    _fill_verified(editor, f"{clip.publication_title}\n\n{description_for(clip, platform='tiktok')}", "a legenda")
    native = page.locator('input[type=radio][name=postSchedule][value=schedule]')
    toggle = _pick(native, page.locator('label:has(input[type=radio][value=schedule])'),
                   page.get_by_role("radio", name=SCHEDULE), label="opção Agendar do TikTok")
    toggle.click(timeout=TIMEOUT)
    if native.count() == 1 and not native.is_checked(timeout=TIMEOUT):
        raise UploadError("O TikTok não manteve a opção Agendar selecionada.")
    picker = _pick(page.locator(".scheduled-picker"), page.locator('[data-e2e=schedule_container]'),
                   label="data e hora do TikTok")
    date = _pick(picker.locator("input[type=date]"), picker.locator('input.TUXTextInputCore-input[value*="-"]'),
                 picker.get_by_role("textbox", name=re.compile(r"^(Date|Data)$", re.I)), label="data do TikTok")
    hour = _pick(picker.locator("input[type=time]"), picker.locator('input.TUXTextInputCore-input[value*=":"]'),
                 picker.get_by_role("textbox", name=re.compile(r"^(Time|Hora)$", re.I)), label="horário do TikTok")
    _tiktok_date(page, date, slot)
    _tiktok_time(page, hour, slot)
    if date.input_value(timeout=TIMEOUT) != slot.date().isoformat() or hour.input_value(
        timeout=TIMEOUT
    ) != slot.strftime("%H:%M"):
        raise UploadError("O TikTok alterou a data ou a hora antes da confirmação.")
    submit = _pick(page.locator("button[data-e2e=post_video_button]").filter(has_text=SCHEDULE),
                   page.get_by_role("button", name=SCHEDULE),
                   label="botão Agendar do TikTok")
    return _submit(page, submit, slot, "tiktok")


class BrowserUploader:
    def __init__(self, youtube_audience: bool | None) -> None:
        self.youtube_audience = youtube_audience
        self.context: BrowserContext
        self._lock = FileLock(str(STATE_DIR / "browser_profile.lock"), timeout=0)
        self._playwright = sync_playwright()

    def __enter__(self) -> Self:
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self._lock.acquire()
        except Timeout as error:
            raise PlatformUnavailable("O perfil de navegador já está aberto. Feche a sessão anterior.") from error
        try:
            self._engine = self._playwright.start()
            chromium = self._engine.chromium
            channel = None if Path(chromium.executable_path).is_file() else "msedge"
            self.context = chromium.launch_persistent_context(
                str(BROWSER_PROFILE), headless=False, timezone_id=PUBLICATION_TIMEZONE.key,
                locale="en-US", channel=channel, timeout=30_000,
            )
            self.context.set_default_timeout(TIMEOUT)
            self.context.set_default_navigation_timeout(25_000)
        except (Error, OSError) as error:
            if hasattr(self, "_engine"):
                self._engine.stop()
            self._lock.release()
            raise PlatformUnavailable("Não foi possível abrir Chromium/Edge. Rode playwright install chromium.") from error
        return self

    def __exit__(self, *args: object) -> None:
        try:
            try:
                self.context.close()
            except Error:
                pass
            self._engine.stop()
        finally:
            self._lock.release()

    def upload(self, clip: ReadyClip, platform: Destination, slot: datetime, begin: Callable[[], None]) -> str | None:
        audience = self.youtube_audience
        if platform == "youtube" and audience is None:
            raise PlatformUnavailable("Defina a opção de conteúdo para crianças nas configurações do YouTube.")
        page: Page | None = None
        started = False

        def begin_checked() -> None:
            nonlocal started
            begin()
            started = True

        try:
            page = self.context.new_page()
            _open_studio(page, platform)
            if platform == "youtube":
                assert audience is not None
                return _youtube(page, clip, slot, begin_checked, audience)
            return _tiktok(page, clip, slot, begin_checked)
        except Error as error:
            if not started:
                raise PlatformUnavailable("Falha ao verificar os controles do Studio antes da transferência. "
                                          "Use Verificar sessões.") from error
            raise UploadError("O Studio excedeu o prazo ou mudou um controle após o envio. Confira o conteúdo remoto.") from error
        except UploadError as error:
            if not started and not isinstance(error, PlatformUnavailable):
                raise PlatformUnavailable(str(error)) from error
            raise
        finally:
            if page is not None:
                try:
                    page.close()
                except Error:
                    pass

    def check_sessions(self, platforms: list[Destination]) -> int:
        failures = 0
        if not platforms:
            logger.warning("Publicação | nenhum destino habilitado nas configurações.")
            return 1
        for platform in platforms:
            page: Page | None = None
            try:
                page = self.context.new_page()
                _open_studio(page, platform)
                if platform == "youtube":
                    _youtube_create(page)
                    if self.youtube_audience is None:
                        raise PlatformUnavailable("Defina o público infantil do YouTube nas configurações.")
                else:
                    _tiktok_file(page)
            except UploadError as error:
                logger.warning("Publicação | {} | {}", platform, error)
                failures += 1
            except Error:
                logger.warning("Publicação | {} | falha ao verificar os controles do Studio.", platform)
                failures += 1
            else:
                logger.info("Publicação | {} | Studio e controle de envio disponíveis.", platform)
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Error:
                        pass
        return failures

    def login(self) -> None:
        pages = []
        for url in STUDIOS.values():
            page = self.context.new_page()
            pages.append(page)
            try:
                page.goto(url, wait_until="domcontentloaded")
            except Error:
                logger.warning("Login | abra {} manualmente na janela do perfil.", url)
        logger.info("Entre nas contas corretas e feche as duas abas do Studio ao terminar.")
        deadline = monotonic() + 900
        while monotonic() < deadline:
            page = next((item for item in pages if not item.is_closed()), None)
            if page is None:
                return
            try:
                page.wait_for_timeout(700)
            except Error:
                continue
        logger.warning("Login | foram atingidos 15 minutos. O navegador será fechado.")
