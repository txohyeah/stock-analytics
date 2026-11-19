"""National real estate and city housing price reports from the NBS release archive."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException, HTTPSConnection
from io import BytesIO
import logging
import math
import posixpath
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener
import unicodedata

logger = logging.getLogger(__name__)
ARCHIVE = "https://www.stats.gov.cn/sj/zxfb/"
BEIJING = timezone(timedelta(hours=8))
ATTACHMENT = re.compile(r"P020[^/]*\.xlsx")
ARTICLE = re.compile(r"t(\d{8})_\d+\.html")
REPORT_TITLE = re.compile(
    r"(\d{4})年(?:(?:1[-—–－至~～](\d{1,2})|(\d{1,2}))月份?|上半年|全年)?"
    r"全国房地产(?:市场基本情况|开发投资(?:和销售情况)?|开发和销售情况)"
    r"(?:(?:增长|下降)[0-9]+(?:\.[0-9]+)?%)?"
)

METRICS = {
    "房地产开发投资": ("investment_ytd", "亿元"),
    "房屋施工面积": ("construction_area_ytd", "万平方米"),
    "房屋新开工面积": ("starts_area_ytd", "万平方米"),
    "房屋竣工面积": ("completion_area_ytd", "万平方米"),
    "新建商品房销售面积": ("sales_area_ytd", "万平方米"),
    "新建商品房销售额": ("sales_amount_ytd", "亿元"),
    "商品房待售面积": ("for_sale_area_end", "万平方米"),
    "房地产开发企业本年到位资金": ("funds_ytd", "亿元"),
}
ALIASES = {
    "商品房销售面积": "新建商品房销售面积",
    "商品房销售额": "新建商品房销售额",
    "新建商品房待售面积": "商品房待售面积",
    "房地产开发企业到位资金": "房地产开发企业本年到位资金",
}
COLUMNS = tuple(column for name, _ in METRICS.values() for column in (name, f"{name}_yoy"))


def official_url(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and (host == "stats.gov.cn" or host.endswith(".stats.gov.cn"))
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443))
    except ValueError:
        return False


class NbsConnection(HTTPSConnection):
    def connect(self):
        super().connect()
        self.sock.settimeout(15)


class NbsHttpsHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(NbsConnection, req, context=self._context)


class NbsRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirects are followed explicitly so the same delay and host check apply.
        return None


class NbsFetcher:
    def __init__(self, budget=None):
        self.opener = build_opener(ProxyHandler({}), NbsHttpsHandler(), NbsRedirectHandler())
        self.next_request = 0.0
        self.deadline = time.monotonic() + budget if budget is not None else math.inf

    def fetch(self, url):
        retries = 0
        redirects = 0
        while True:
            if not official_url(url):
                raise ValueError(f"非统计局 HTTPS URL: {url}")
            now = time.monotonic()
            if max(now, self.next_request) >= self.deadline:
                raise TimeoutError("统计局抓取达到本轮预算")
            time.sleep(max(0, self.next_request - now))
            retry_after = None
            try:
                request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; stock-analytics)"})
                with self.opener.open(request, timeout=5) as response:
                    return response.read()
            except HTTPError as exc:
                with exc:
                    location = exc.headers.get("Location")
                    if exc.code in (301, 302, 303, 307, 308) and location and redirects < 5:
                        url = urldefrag(urljoin(url, location)).url
                        redirects += 1
                        continue
                    if exc.code != 429 and not 500 <= exc.code < 600:
                        raise
                    if retries == 2:
                        raise
                    retry_after = exc.headers.get("Retry-After")
            except (URLError, TimeoutError) as exc:
                if isinstance(exc, URLError) and not isinstance(exc.reason, TimeoutError):
                    raise
                if retries == 2:
                    raise
            finally:
                self.next_request = time.monotonic() + 1.5
            wait = (3, 9)[retries]
            if retry_after:
                try:
                    wait = int(retry_after) if retry_after.isdecimal() else (
                        parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                    ).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    pass
            self.next_request = max(self.next_request, time.monotonic() + wait)
            retries += 1


def compact(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value if value is not None else "")))


def report_month(title):
    match = REPORT_TITLE.search(compact(title))
    if not match:
        return None
    year, cumulative, single = match.groups()
    if "上半年" in match.group(0):
        month = 6
    else:
        month = int(cumulative or single or 12)
    return f"{year}{month:02d}" if 1 <= month <= 12 else None


class ReleasePage(HTMLParser):
    def __init__(self, payload):
        super().__init__()
        self.links = []
        self.headings = []
        self.table_titles = []
        self.publication_dates = []
        self.tables = []
        self.table_contexts = []
        self._table_context = []
        self._in_caption = False
        self._link = None
        self._heading = None
        self._table_depth = 0
        self._cell = None
        self._row = None
        self.feed(payload.decode("utf-8-sig"))
        self.close()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self._link = (attrs["href"], attrs.get("title"), [])
        if tag in ("title", "h1", "h2", "h3"):
            self._heading = tag, []
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self.tables.append([])
                self.table_contexts.append(self._table_context)
                self._table_context = []
        if self._table_depth != 1:
            return
        if tag == "caption":
            self._in_caption = True
        if tag == "tr":
            self._row = []
        if tag in ("td", "th") and self._row is not None:
            self._cell = (attrs, [])

    def handle_data(self, data):
        for match in re.finditer(r"(?<!\d)(\d{4})/(\d{1,2})/(\d{1,2})\s+\d{1,2}:\d{2}", data):
            self.publication_dates.append("".join(part.zfill(2) for part in match.groups()))
        if not self._table_depth:
            self._table_context.append(data)
        elif self._in_caption and self._table_depth == 1:
            self.table_contexts[-1].append(data)
        if self._link:
            self._link[2].append(data)
        if self._heading:
            self._heading[1].append(data)
        if self._cell and self._table_depth == 1:
            self._cell[1].append(data)
        if compact(data).startswith("表1") and report_month(data):
            self.table_titles.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._link:
            href, title, parts = self._link
            self.links.append((href, title or "".join(parts)))
            self._link = None
        if self._heading and tag == self._heading[0]:
            self.headings.append("".join(self._heading[1]))
            self._heading = None
        if self._table_depth == 1:
            if tag in ("caption", "table"):
                self._in_caption = False
            if tag in ("td", "th") and self._cell:
                attrs, parts = self._cell
                self._row.append(("".join(parts), attrs.get("rowspan", "1"), attrs.get("colspan", "1")))
                self._cell = None
            if tag == "tr" and self._row is not None:
                self.tables[-1].append(self._row)
                self._row = None
        if tag == "table":
            self._table_depth -= 1


def attachment_urls(page, url):
    candidates = (urldefrag(urljoin(url, href)).url for href, _ in page.links)
    return list(dict.fromkeys(candidate for candidate in candidates if official_url(candidate)
                             and ATTACHMENT.fullmatch(posixpath.basename(urlsplit(candidate).path))))


def discover(fetch, months, month_from_title=report_month):
    """Read newest-first archive pages until the requested period is covered."""
    reports = {}
    earliest = min(months)
    for page_num in range(1000):
        url = ARCHIVE if not page_num else urljoin(ARCHIVE, f"index_{page_num}.html")
        try:
            page = ReleasePage(fetch(url))
        except HTTPError as exc:
            if page_num and exc.code == 404:
                break
            raise
        dates = []
        for href, title in page.links:
            article = urldefrag(urljoin(url, href)).url
            match = ARTICLE.fullmatch(posixpath.basename(urlsplit(article).path))
            if not match or not official_url(article):
                continue
            published = match[1]
            # Footer and navigation links can use article URLs with much older dates.
            if re.search(r"\d{4}年", compact(title)):
                dates.append(published)
            month = month_from_title(title)
            if month in months:
                reports.setdefault(month, {})[article] = published
        if not dates:
            raise ValueError(f"统计局发布索引无有效正文链接: {url}")
        if min(dates)[:6] < earliest or months <= reports.keys():
            break
    else:
        raise ValueError("统计局发布索引达到分页上限")
    return {month: sorted(entries, key=lambda url: (-int(entries[url]), url))
            for month, entries in reports.items()}


def number(value, *, yoy=False, excel_percent=False):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value) * (100 if excel_percent else 1)
        if math.isfinite(result):
            return round(result, 12) if excel_percent else result
        raise ValueError(f"无效地产指标数值: {value}")
    value = compact(value).replace("−", "-")
    if value in ("", "-", "--", "—", "–", "…", "..."):
        return None
    if yoy:
        value = value.removesuffix("%")
    if not re.fullmatch(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?", value):
        raise ValueError(f"无效地产指标数值: {value}")
    result = float(value.replace(",", ""))
    if not math.isfinite(result):
        raise ValueError(f"无效地产指标数值: {value}")
    return result


def table_header(values):
    return (len(values) == 3 and compact(values[0]) == "指标"
            and compact(values[1]) in {"绝对量", "绝对数"}
            and compact(values[2]) in {"同比增长", "同比增长(%)", "比上年增长", "比上年增长(%)"})


def parse_metrics(rows):
    result = {}
    legacy = set()
    sales_labels = set()
    for values, percent in rows:
        if not values:
            continue
        label = compact(values[0])
        name, _, unit = label.partition("(")
        canonical = ALIASES.get(name, name)
        if canonical not in METRICS:
            continue
        field, expected_unit = METRICS[canonical]
        if unit != expected_unit + ")" or field in result or len(values) != 3:
            raise ValueError(f"地产总计行单位、列数或唯一性异常: {label}")
        if field in {"sales_area_ytd", "sales_amount_ytd"}:
            sales_labels.add(field)
            if name != canonical:
                legacy.add(field)
        result[field] = number(values[1])
        result[f"{field}_yoy"] = number(values[2], yoy=True, excel_percent=percent)
    if missing := set(COLUMNS) - result.keys():
        raise ValueError(f"地产表1缺少总计: {', '.join(sorted(missing))}")
    if legacy and legacy != sales_labels:
        raise ValueError("地产表1销售面积与销售额的统计标签不一致")
    version = "nbs-commodity-housing-v1" if legacy else "nbs-new-commodity-housing-v1"
    return version, result


def parse_xlsx(payload, month):
    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True)
    try:
        rows = []
        for cells in workbook["表1"].iter_rows():
            values = [cell.value for cell in cells]
            while len(values) > 3 and values[-1] is None:
                values.pop()
            for value in values:
                if value and (period := report_month(value)) and period != month:
                    raise ValueError(f"地产 XLSX 表1报告期 {period} 与发布标题 {month} 不一致")
            percent = len(values) == 3 and isinstance(values[2], (int, float)) and "%" in cells[2].number_format
            rows.append((values, percent))
        for index, (values, _) in enumerate(rows):
            if table_header(values):
                return parse_metrics(rows[index + 1:])
        raise ValueError("地产 XLSX 表1缺少有效表头")
    finally:
        workbook.close()


def expand_table(table):
    grid = [{} for _ in table]
    for row_idx, cells in enumerate(table):
        col = 0
        for value, rowspan, colspan in cells:
            while col in grid[row_idx]:
                col += 1
            height, width = int(rowspan), int(colspan)
            if not 1 <= height <= len(table) - row_idx or not 1 <= width <= 64:
                raise ValueError("地产 HTML 表格跨度无效")
            for row in grid[row_idx:row_idx + height]:
                for idx in range(col, col + width):
                    if idx in row:
                        raise ValueError("地产 HTML 表格跨度重叠")
                    row[idx] = value
            col += width
    return [[row.get(col, "") for col in range(max(row, default=-1) + 1)] for row in grid]


def parse_html(page, month):
    if any(report_month(title) != month for title in page.table_titles):
        raise ValueError(f"地产 HTML 表1报告期与发布标题 {month} 不一致")
    matches = []
    for table in page.tables:
        if not any(compact(cell[0]) == "指标" for row in table for cell in row):
            continue
        rows = expand_table(table)
        for index, row in enumerate(rows):
            if table_header(row):
                matches.append(parse_metrics((values, False) for values in rows[index + 1:]))
                break
    if not matches or any(result != matches[0] for result in matches):
        raise ValueError("地产 HTML 表1缺失或多个版本不一致")
    return matches[0]


def article_date(url):
    return ARTICLE.fullmatch(posixpath.basename(urlsplit(url).path))[1]


def release_date(page, url, month):
    stamped = article_date(url)
    if stamped != "20230203" or month >= "202302":
        return stamped
    # The migration URL date is not the original publication date.
    dates = {value for value in page.publication_dates if month <= value[:6] <= shift_month(
        datetime.strptime(month, "%Y%m").date(), 2
    ).strftime("%Y%m")}
    if len(dates) != 1:
        raise ReportValidationError(f"{month} 迁移页缺少可确认的原始发布日期")
    return dates.pop()


def fetch_report(fetch, url, month):
    page = ReleasePage(fetch(url))
    if {period for title in page.headings if (period := report_month(title))} != {month}:
        raise ValueError(f"地产发布页标题与报告期 {month} 不一致")
    for attachment in attachment_urls(page, url):
        try:
            version, metrics = parse_xlsx(fetch(attachment), month)
            break
        except Exception as exc:
            # openpyxl can raise zip, XML, or workbook structure errors.
            logger.warning("cn_realestate %s XLSX %s: %s", month, attachment, exc)
    else:
        version, metrics = parse_html(page, month)
        logger.info("cn_realestate %s 使用 HTML 表1", month)
    return dict(month=month, release_date=release_date(page, url, month), source_url=url,
                definition_version=version, **metrics)


def shift_month(value, offset):
    ordinal = value.year * 12 + value.month - 1 + offset
    year, month = divmod(ordinal, 12)
    return date(year, month + 1, 1)


def report_window(start, end, mode, today, *, include_january=False):
    current = shift_month(today, 0)
    if mode == "history":
        start = shift_month(datetime.strptime(start, "%Y%m%d").date(), 0)
        end = min(current, shift_month(datetime.strptime(end, "%Y%m%d").date(), 0))
    else:
        start, end = shift_month(today, -2), current
    months = set()
    while start <= end:
        if include_january or start.month != 1:
            months.add(start.strftime("%Y%m"))
        start = shift_month(start, 1)
    return months


def write_report(store, dataset, row):
    table = dataset.table_name
    fields = ", ".join(f"{column} REAL" for column in COLUMNS)
    store.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
        month TEXT NOT NULL PRIMARY KEY,
        release_date TEXT NOT NULL,
        source_url TEXT NOT NULL,
        definition_version TEXT NOT NULL,
        {fields}
    )""")
    store.execute("BEGIN IMMEDIATE")
    try:
        previous = store.query_one(
            f"SELECT release_date, definition_version FROM {table} WHERE month = ?", (row["month"],)
        )
        if previous and previous[0] > row["release_date"]:
            store.commit()
            return 0
        if previous and previous[1] != row["definition_version"]:
            raise ValueError("地产统计定义变化，需人工核对修订")
        columns = ("month", "release_date", "source_url", "definition_version", *COLUMNS)
        return store.upsert(table, columns, [[row[column] for column in columns]], dataset.unique_columns, 1)
    except Exception:
        store.execute("ROLLBACK")
        raise


class ReportValidationError(ValueError):
    """A published period failed validation and must stay frozen."""


def sync_nbs_monthly(ctx, dataset, months, month_from_title, ingest, failure_message, *, pending_months=None):
    store = ctx.store
    name = dataset.name
    if store.driver != "sqlite":
        raise ValueError(f"{name} 需要 SQLite")
    if pending_months is not None:
        months = months & pending_months
    if not months:
        return 0, 0

    history = ctx.mode == "history"
    fetch = NbsFetcher(budget=None if history else 300).fetch
    pending_table = f"{name}_pending"
    store.execute(f"""CREATE TABLE IF NOT EXISTS {pending_table} (
        month TEXT NOT NULL, source_url TEXT NOT NULL, PRIMARY KEY (month, source_url)
    )""")
    pending = {}
    for month, url in store.query(f"SELECT month, source_url FROM {pending_table}"):
        if not history or month in months:
            pending.setdefault(month, []).append(url)
    failures = []
    discover_months = months - pending.keys() if history else months
    try:
        reports = discover(fetch, discover_months, month_from_title) if discover_months and pending_months is None else {}
    except (OSError, HTTPException, ValueError) as exc:
        reports = {}
        failures.append(f"发布索引: {exc}")
        logger.warning("%s 发布索引抓取失败: %s", name, exc)
    known = sorted({(month, url) for month, urls in reports.items() for url in urls})
    for month, url in known:
        store.execute(
            f"INSERT INTO {pending_table} (month, source_url) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (month, url),
        )
    store.commit()
    if history and pending_months is None:
        failures.extend(f"{month}: 官方发布索引未找到" for month in sorted(months - reports.keys() - pending.keys()))
    for month, urls in pending.items():
        reports[month] = sorted(
            set(reports.get(month, [])) | set(urls),
            key=lambda url: (-int(article_date(url)), url),
        )
    fetched = affected = 0
    for month, urls in sorted(reports.items(), reverse=True):
        for url in urls:
            try:
                fetched_rows, affected_rows = ingest(fetch, url, month)
            except ReportValidationError as exc:
                failures.append(f"{month}: {exc}，已有数据冻结")
                logger.warning("%s %s 校验失败，冻结该期: %s", name, month, exc)
                break
            except (OSError, HTTPException, ValueError) as exc:
                logger.warning("%s %s %s 校验或抓取失败: %s", name, month, url, exc)
                continue
            fetched += fetched_rows
            affected += affected_rows
            # A valid mirror retires older and same-day candidates for the month.
            retired = set(urls) | set(pending.get(month, []))
            for candidate in retired:
                if article_date(candidate) <= article_date(url):
                    store.execute(
                        f"DELETE FROM {pending_table} WHERE month = ? AND source_url = ?",
                        (month, candidate),
                    )
            store.commit()
            logger.info("%s %s source=%s fetched=%s affected=%s", name, month, url, fetched_rows, affected_rows)
            break
        else:
            failures.append(f"{month}: {failure_message}，已有数据冻结")
            logger.warning("%s %s %s，冻结该期", name, month, failure_message)
    if failures:
        raise ValueError(f"{name} fetched={fetched} affected={affected}: " + "; ".join(failures))
    return fetched, affected


def sync_nbs_realestate(ctx, dataset, start_date, end_date, ts_code, *, pending_months=None):
    months = report_window(start_date, end_date, ctx.mode, datetime.now(BEIJING).date())

    def ingest(fetch, url, month):
        row = fetch_report(fetch, url, month)
        return 1, write_report(ctx.store, dataset, row)

    return sync_nbs_monthly(ctx, dataset, months, report_month, ingest,
                            "XLSX / HTML 均无法取得有效数据", pending_months=pending_months)


HOUSE_PRICE_TITLE = re.compile(r"(\d{4})年(\d{1,2})月份?70个大中城市商品住宅销售价格变动情况")
HOUSE_PRICE_TABLE = re.compile(
    r"表([12]):?(\d{4})年(\d{1,2})月份?70个大中城市(新建商品住宅|二手住宅)销售价格指数"
)
HOUSE_PRICE_COLUMNS = ("new_yoy_index", "new_mom_index", "used_yoy_index", "used_mom_index")


def house_price_month(title):
    match = HOUSE_PRICE_TITLE.search(compact(title))
    if match and 1 <= int(match[2]) <= 12:
        return f"{match[1]}{int(match[2]):02d}"
    return None


def parse_house_price_table(table, month, *, fixed_base=None):
    rows = [tuple(map(compact, row)) for row in expand_table(table)]
    january = month.endswith("01")
    fixed_header = ("城市", "环比", "同比", "定基")
    if fixed_base is None:
        for index, row in enumerate(rows):
            if len(row) == 8 and row == fixed_header * 2 and index + 1 < len(rows):
                next_row = rows[index + 1]
                match = re.fullmatch(r"(\d{4})年=100", next_row[3]) if len(next_row) == 8 else None
                if match:
                    fixed_base = match.group(1)
                break
    variants = []
    head = ("城市", "环比", "同比")
    base = ("上月=100", "上年同月=100")
    if fixed_base:
        variants.append((head + ("定基",), base + (f"{fixed_base}年=100",)))
    elif january:
        variants.append((head, base))
        # 2023-01 起 1 月表也带「累计」第三列
        variants.append((head + ("累计",), base + ("上年同期=100",)))
    else:
        variants.append((head + (f"1-{int(month[-2:])}月平均",), base + ("上年同期=100",)))
        # 2023-01 的页面第三列标题直接写「累计」
        variants.append((head + ("累计",), base + ("上年同期=100",)))
    data = None
    for headers, bases in variants:
        width = len(headers)
        expected_bases = (("城市", *bases), ("", *bases))
        combined = (headers[0], *(label + base for label, base in zip(headers[1:], bases)))
        for i, row in enumerate(rows):
            if row == headers * 2 and i + 1 < len(rows):
                next_row = rows[i + 1]
                if len(next_row) == 2 * width and all(
                    next_row[start:start + width] in expected_bases for start in (0, width)
                ):
                    data = rows[i + 2:]
                    break
            if row == combined * 2:
                data = rows[i + 1:]
                break
        if data is not None:
            break
    if data is None:
        raise ReportValidationError("70 城总指数表头或比较基数无效")

    data = [row for row in data if any(row)]
    if fixed_base and len(data) != 35:
        raise ReportValidationError(f"70 城旧版总指数表实际有 {len(data)} 个数据行")
    cities = {}
    for row in data:
        if len(row) != 2 * width:
            raise ReportValidationError("70 城总指数数据列数无效")
        for start in (0, width):
            cells = row[start:start + width]
            city = cells[0]
            if not any(cells):
                continue
            if not re.fullmatch(r"[\u3400-\u9fff]+", city) or city in cities:
                raise ReportValidationError(f"70 城总指数城市名无效或重复: {city}")
            indices = tuple(number(value) for value in cells[1:])
            if any(value is None or value <= 0 for value in indices[:2]):
                raise ReportValidationError(f"70 城总指数缺失或无效: {city}")
            cities[city] = indices
    if len(cities) != 70:
        raise ReportValidationError(f"70 城总指数实际有 {len(cities)} 城")
    return cities


def legacy_house_price_tables(page, month):
    candidates = []
    header = ("城市", "环比", "同比", "定基")
    for table in page.tables:
        # Ignore hotspot comparison and area breakdowns before inspecting headers.
        if len(table) not in (36, 37, 38):
            continue
        rows = [tuple(map(compact, row)) for row in expand_table(table)]
        for index, row in enumerate(rows):
            if len(row) != 8:
                continue
            base = re.fullmatch(r"定基(2015|2020)年=100", row[3])
            if row == header * 2 or base:
                # The declared baseline must match on both sides of the table.
                if not base and index + 1 < len(rows) and len(rows[index + 1]) == 8:
                    base = re.fullmatch(r"(2015|2020)年=100", rows[index + 1][3])
                if not base:
                    raise ReportValidationError("70 城旧版定基表比较基数无效")
                candidates.append(parse_house_price_table(table, month, fixed_base=base[1]))
                break
    if not candidates:
        return {}
    if len(candidates) < 2 or any(
        table != candidates[index % 2] for index, table in enumerate(candidates[2:], start=2)
    ):
        raise ReportValidationError("70 城旧版总指数表缺失或重复表数值不一致")
    return dict(zip(("1", "2"), candidates[:2]))


def parse_house_price(page, month):
    if {period for title in page.headings if (period := house_price_month(title))} != {month}:
        raise ReportValidationError(f"70 城发布页标题与报告期 {month} 不一致")
    totals = legacy_house_price_tables(page, month) if month < "202201" else {}
    if not totals:
        totals = modern_house_price_tables(page, month)
    if totals.keys() != {"1", "2"} or totals["1"].keys() != totals["2"].keys():
        raise ReportValidationError("70 城新房和二手房总指数表缺失或城市集合不一致")
    return [
        (city, new[1], new[0], totals["2"][city][1], totals["2"][city][0])
        for city, new in sorted(totals["1"].items())
    ]


def modern_house_price_tables(page, month):
    totals = {}
    for table, context in zip(page.tables, page.table_contexts):
        matches = list(HOUSE_PRICE_TABLE.finditer(compact("".join(context))))
        if not matches:
            continue
        match = matches[-1]
        key, year, period, category = match.groups()
        if f"{year}{int(period):02d}" != month or (key == "1") != (category == "新建商品住宅"):
            raise ReportValidationError("70 城总指数表标题或报告期无效")
        try:
            cities = parse_house_price_table(table, month)
        except ValueError as exc:
            raise ReportValidationError(f"70 城表{key}: {exc}") from exc
        if key in totals and totals[key] != cities:
            raise ReportValidationError(f"70 城表{key}重复表数值不一致")
        totals[key] = cities
    return totals


def write_house_price(store, dataset, month, released, url, prices):
    version = "nbs-70city-v2" if month >= "202601" else "nbs-70city-v1"
    table = dataset.table_name
    fields = ", ".join(f"{column} REAL" for column in HOUSE_PRICE_COLUMNS)
    store.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
        month TEXT NOT NULL,
        city TEXT NOT NULL,
        release_date TEXT NOT NULL,
        source_url TEXT NOT NULL,
        definition_version TEXT NOT NULL,
        {fields},
        PRIMARY KEY (month, city)
    )""")
    columns = ("month", "city", "release_date", "source_url", "definition_version", *HOUSE_PRICE_COLUMNS)
    store.execute("BEGIN IMMEDIATE")
    try:
        existing = store.query(
            f"SELECT DISTINCT release_date, definition_version FROM {table} WHERE month = ?", (month,)
        )
        if any(previous_date > released for previous_date, _ in existing):
            store.commit()
            return 0
        if any(previous_version != version for _, previous_version in existing):
            raise ReportValidationError("70 城统计定义变化，需人工核对修订")
        rows = [(month, city, released, url, version, *indices) for city, *indices in prices]
        # Reconcile the entire validated snapshot within the same transaction.
        placeholders = ", ".join("?" for _ in prices)
        store.execute(
            f"DELETE FROM {table} WHERE month = ? AND city NOT IN ({placeholders})",
            (month, *(price[0] for price in prices)),
        )
        return store.upsert(table, columns, rows, dataset.unique_columns, len(rows))
    except Exception:
        store.execute("ROLLBACK")
        raise


def sync_nbs_house_price(ctx, dataset, start_date, end_date, ts_code, *, pending_months=None):
    months = report_window(start_date, end_date, ctx.mode, datetime.now(BEIJING).date(), include_january=True)

    def ingest(fetch, url, month):
        page = ReleasePage(fetch(url))
        prices = parse_house_price(page, month)
        released = release_date(page, url, month)
        affected = write_house_price(ctx.store, dataset, month, released, url, prices)
        return len(prices), affected

    return sync_nbs_monthly(ctx, dataset, months, house_price_month, ingest,
                            "70 城官方报告无有效数据", pending_months=pending_months)
