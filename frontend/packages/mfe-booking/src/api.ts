import type { ApiClient } from '@am/platform';

/** Десятичное число строкой, как его отдаёт сервис: так не теряется точность. */
export type Decimal = string;
export type Side = 'buy' | 'sell';
export type Status = 'entered' | 'confirmed' | 'cancelled';

export interface Portfolio {
  readonly id: string;
  readonly code: string;
  readonly name: string;
  readonly kind: 'compound' | 'physical';
  readonly is_fund: boolean;
  readonly parent_ids: readonly string[];
  readonly fund_id: string | null;
  readonly account_id?: string | null;
  /** Только у фонда: сюда проводятся паи и расходы (решение 35). */
  readonly treasury_id?: string | null;
}

/** Пара счетов фонда: денежный и депо. */
export interface Account {
  readonly id: string;
  readonly fund_id: string;
  readonly code: string;
  readonly name: string;
  readonly cash_kind: 'broker' | 'bank';
  readonly institution: string;
}

export interface Instrument {
  readonly id: string;
  readonly secid: string;
  readonly kind: 'bond' | 'fund_share';
  readonly short_name: string;
}

/** Подсказка для формы: дата расчётов T+1, номинал и НКД на неё (решение 86). */
export interface Defaults {
  readonly instrument_id: string;
  readonly kind: 'bond' | 'fund_share';
  readonly settle_date: string;
  readonly face_value: Decimal | null;
  readonly accrued: Decimal | null;
}

export interface TradeVersion {
  readonly number: number;
  readonly status: Status;
  readonly author: string;
  readonly created_at: string;
  readonly comment: string | null;
  /** Какие поля изменились относительно предыдущей версии. */
  readonly changed: readonly string[];
}

/** Покупка или продажа; РЕПО с НКЦ (design/07): сторона — первой части, sell — прямое. */
export type TradeKind = 'outright' | 'repo';

export interface Trade {
  readonly id: string;
  readonly number: number;
  readonly status: Status;
  readonly portfolio_id: string;
  readonly portfolio_code: string | null;
  /** У РЕПО с КСУ бумаги нет. */
  readonly instrument_id: string | null;
  readonly instrument_kind: 'bond' | 'fund_share' | 'ksu';
  readonly secid: string;
  readonly short_name: string;
  readonly side: Side;
  readonly quantity: number;
  readonly price: Decimal;
  readonly face_value: Decimal | null;
  readonly accrued: Decimal | null;
  readonly amount: Decimal;
  readonly fee: Decimal;
  readonly trade_at: string;
  readonly trade_date: string;
  readonly settle_date: string;
  readonly venue: 'exchange' | 'negotiated' | 'otc';
  readonly counterparty: string | null;
  readonly external_id: string | null;
  readonly kind: TradeKind;
  /** РЕПО: % годовых, дата и сумма второй части по отчёту брокера. */
  readonly repo_rate: Decimal | null;
  readonly second_date: string | null;
  readonly second_amount: Decimal | null;
  readonly comment: string | null;
  readonly author: string;
  readonly created_at: string;
  readonly versions: readonly TradeVersion[];
  readonly warnings: readonly string[];
  /** Фонд закрыт по этот день: сделку с более ранней датой не изменить (design/08). */
  readonly closed_through: string | null;
}

export interface TradeInput {
  readonly kind: TradeKind;
  readonly portfolio_id: string;
  readonly instrument_id: string | null;
  readonly side: Side;
  readonly quantity: number;
  readonly price: string;
  readonly trade_at: string;
  readonly settle_date: string;
  readonly face_value: string | null;
  readonly accrued: string | null;
  readonly fee: string;
  readonly venue: 'exchange' | 'negotiated' | 'otc';
  readonly counterparty: string | null;
  readonly external_id: string | null;
  readonly comment: string | null;
  /** РЕПО с КСУ: сумма первой части. */
  readonly amount: string | null;
  readonly repo_rate: string | null;
  readonly second_date: string | null;
  readonly second_amount: string | null;
}

export interface Lot {
  readonly portfolio_code: string;
  readonly trade_id: string;
  readonly opened_at: string;
  readonly quantity: number;
  readonly price: Decimal;
  readonly face: Decimal | null;
  readonly cost: Decimal;
  readonly accrued_paid: Decimal;
}

export interface Line {
  readonly instrument_id: string;
  readonly kind: 'bond' | 'fund_share';
  readonly secid: string;
  readonly short_name: string;
  readonly trade_quantity: number;
  readonly settle_quantity: number;
  readonly cost: Decimal;
  readonly accrued_paid: Decimal;
  readonly average_price: Decimal | null;
  readonly lots: readonly Lot[];
  /** Цена для оценки на конец дня: облигация — %, пай — ₽; null — нет цены или расчёта. */
  readonly price: Decimal | null;
  /** Стоимость по чистой цене. */
  readonly clean: Decimal;
  /** НКД в оценке — на дату расчётов T+1 (решение 102). */
  readonly accrued_value: Decimal;
  /** Купоны к получению: дата фиксации прошла, выплаты ещё не было. */
  readonly coupon_due: Decimal;
  /** Погашение номинала к получению по номиналу: дата фиксации прошла (решение 149). */
  readonly principal_due: Decimal;
  readonly unrealized: Decimal;
  readonly revaluation: Decimal;
  readonly realized: Decimal;
  readonly coupon: Decimal;
  readonly fees: Decimal;
  /** Результат дня по бумаге. */
  readonly result: Decimal;
  readonly flags: readonly ValuationFlag[];
  /** Стоимость позиции: чистая, НКД, купоны и погашение к получению (решение 183). */
  readonly value: Decimal;
  /** Доля в СЧА и в активах портфеля, %; null — оценки на день нет. */
  readonly nav_share: Decimal | null;
  readonly assets_share: Decimal | null;
  /** ₽ за 1 бп на всю позицию. */
  readonly dv01: Decimal | null;
  /**
   * Процентный и кредитный DV01 позиции, ₽ за 1 бп (решение 182): фикс — оба по доходности,
   * флоатер — до ближайшего купона и по спреду, линкер — 0 и по спреду, у ОФЗ кредитный — 0.
   */
  readonly rate_dv01: Decimal | null;
  readonly rate_dv01_continuous: Decimal | null;
  readonly credit_dv01: Decimal | null;
  readonly credit_dv01_continuous: Decimal | null;
  readonly duration: Decimal | null;
  /** yield — по доходности, spread — по спреду (флоатер, линкер). */
  readonly metrics_basis: 'yield' | 'spread' | null;
  /** Тип облигации из расчёта сервиса цен; null — расчёта нет. */
  readonly bond_type: BondType | null;
  /** Фиксированный купон: доходность к оферте или погашению, % — годовая и непрерывная. */
  readonly yield_percent: Decimal | null;
  readonly yield_continuous: Decimal | null;
  /** Флоатер и линкер: спред, бп — годовой и непрерывный. */
  readonly spread_bp: Decimal | null;
  readonly spread_continuous_bp: Decimal | null;
  readonly horizon_kind: 'offer' | 'maturity' | null;
  readonly horizon_date: string | null;
  /** В непрерывной капитализации: дюрация (Маколея) и DV01 на всю позицию. */
  readonly duration_continuous: Decimal | null;
  readonly dv01_continuous: Decimal | null;
  /** Результат и реализованный результат за периоды (решение 164). */
  readonly periods: Readonly<Record<Period, PeriodTotal>>;
}

export type BondType = 'fixed' | 'floater' | 'linker';

/** Периоды результата: неделя и 30 дней — скользящие, остальные — с начала. */
export type Period = 'week' | 'days30' | 'month' | 'quarter' | 'year';

export interface PeriodTotal {
  readonly result: Decimal;
  readonly realized: Decimal;
}

/** Почему оценка неполная или неточная (design/06). */
export type ValuationFlag =
  | 'no_price'
  | 'stale_price'
  | 'no_accrued'
  | 'no_face'
  | 'coupon_unknown'
  | 'principal_unknown'
  | 'due_estimated';

/** Стоимость портфеля на конец дня и результат дня по частям. */
export interface DayResult {
  readonly value: Decimal;
  /** Приток: паи, переводы из других портфелей фонда. */
  readonly flows: Decimal;
  readonly revaluation: Decimal;
  readonly realized: Decimal;
  readonly coupon: Decimal;
  readonly fees: Decimal;
  readonly expenses: Decimal;
  /** Начисленные вознаграждение и комиссии от СЧА. */
  readonly charges: Decimal;
  /** Корректировка комиссий от СЧА при выплате: факт минус начисленное за период. */
  readonly correction: Decimal;
  /** Проценты по РЕПО: доход по обратному, расход по прямому. */
  readonly repo: Decimal;
  readonly total: Decimal;
  readonly receivable: Decimal;
  readonly payable: Decimal;
  readonly flags: readonly ValuationFlag[];
}

export type MovementKind =
  | 'settlement'
  | 'fee'
  | 'coupon'
  | 'amortization'
  | 'redemption'
  | 'payment_unknown'
  | 'unit_issue'
  | 'unit_redemption'
  | 'unit_settlement'
  | 'fee_payment'
  | 'expense_accrual'
  | 'expense_payment'
  | 'transfer_out'
  | 'transfer_in'
  | 'repo_first'
  | 'repo_second'
  | 'repo_contribution'
  | 'coupon_forecast';

export interface Movement {
  readonly kind: MovementKind;
  /** У денежных операций бумаги нет. */
  readonly instrument_id: string | null;
  readonly trade_id: string | null;
  readonly operation_id: string | null;
  readonly quantity: number;
  readonly cash: Decimal;
}

/** Паи, требования и обязательства — у казначейского портфеля фонда. */
export interface FundFigures {
  readonly units: Decimal;
  /** К пайщикам: паи выданы, деньги не пришли. */
  readonly claims: Decimal;
  /** Перед пайщиками: паи погашены, деньги не ушли. */
  readonly obligations: Decimal;
  /** Начисленные и не выплаченные расходы. */
  readonly expenses: Decimal;
}

export interface PortfolioState extends FundFigures {
  readonly id: string;
  readonly code: string;
  readonly name: string;
  /** День расчёта; null — расчёта ещё нет. */
  readonly as_of: string | null;
  /** Стоит в очереди пересчёта с этой даты. */
  readonly waiting_since: string | null;
  readonly cash: Decimal;
  readonly movements: readonly Movement[];
  readonly result: DayResult | null;
}

export interface Positions extends FundFigures {
  readonly portfolio_id: string;
  readonly code: string;
  readonly name: string;
  readonly date: string;
  readonly cash: Decimal;
  readonly portfolios: readonly PortfolioState[];
  readonly lines: readonly Line[];
  /** Сумма по портфелям, посчитанным на этот день; null — расчёта на день нет. */
  readonly result: DayResult | null;
  /** СЧА (у портфеля внутри фонда — его стоимость), активы, обязательства (решение 183). */
  readonly nav: Decimal;
  readonly assets: Decimal;
  readonly liabilities: Decimal;
  /** Плечо — активы / СЧА; null — СЧА не больше нуля. */
  readonly leverage: Decimal | null;
  /** Процентный и кредитный DV01 портфеля, ₽ за 1 бп — порознь; null — не у всех бумаг есть. */
  readonly rate_dv01: Decimal | null;
  readonly rate_dv01_continuous: Decimal | null;
  readonly credit_dv01: Decimal | null;
  readonly credit_dv01_continuous: Decimal | null;
  /** Открытые сделки РЕПО на дату. */
  readonly repos: readonly RepoLine[];
  /** Бумаги, которых в позиции уже нет: результат за периоды одной суммой. */
  readonly closed: Readonly<Record<Period, PeriodTotal>>;
  /** Соседние торговые дни; null — календарь недоступен. */
  readonly previous_day: string | null;
  readonly next_day: string | null;
}

/** Открытая сделка РЕПО: долг и начисленные проценты (design/07). */
export interface RepoLine {
  readonly id: string;
  readonly portfolio_id: string;
  readonly portfolio_code: string;
  /** Прямое: фонд привлёк деньги под бумаги. */
  readonly direct: boolean;
  /** null — КСУ. */
  readonly instrument_id: string | null;
  readonly secid: string;
  readonly short_name: string;
  readonly quantity: number;
  readonly rate: Decimal;
  readonly first_date: string;
  readonly second_date: string;
  readonly second_amount: Decimal;
  readonly principal: Decimal;
  readonly accrued: Decimal;
  /** В стоимости портфеля: требование +, обязательство −. */
  readonly value: Decimal;
}

export interface ResultDay {
  readonly date: string;
  readonly value: Decimal;
  readonly flows: Decimal;
  readonly revaluation: Decimal;
  readonly realized: Decimal;
  readonly coupon: Decimal;
  readonly fees: Decimal;
  readonly expenses: Decimal;
  readonly charges: Decimal;
  readonly correction: Decimal;
  readonly repo: Decimal;
  readonly total: Decimal;
  readonly flags: readonly ValuationFlag[];
}

export interface ResultLine {
  readonly instrument_id: string;
  readonly secid: string;
  readonly short_name: string;
  readonly revaluation: Decimal;
  readonly realized: Decimal;
  readonly coupon: Decimal;
  readonly fees: Decimal;
  readonly total: Decimal;
}

/** Финансовый результат за период: по дням и по бумагам (design/06). */
export interface Results {
  readonly portfolio_id: string;
  readonly code: string;
  readonly name: string;
  readonly first: string;
  readonly last: string;
  readonly portfolios: readonly string[];
  readonly waiting_since: string | null;
  readonly days: readonly ResultDay[];
  readonly lines: readonly ResultLine[];
}

/** Периоды отчёта о финансовом результате (решение 167); custom — свой период. */
export type SummaryKey = 'day' | 'week' | 'days30' | 'quarter' | 'year' | 'all' | 'custom';

export interface PeriodResult {
  readonly key: SummaryKey;
  readonly first: string;
  readonly last: string;
  readonly days: number;
  readonly revaluation: Decimal;
  readonly realized: Decimal;
  readonly coupon: Decimal;
  readonly fees: Decimal;
  readonly repo: Decimal;
  readonly expenses: Decimal;
  readonly charges: Decimal;
  readonly correction: Decimal;
  readonly total: Decimal;
  /** Приток: паи и переводы из других портфелей фонда. */
  readonly flows: Decimal;
  readonly start_value: Decimal;
  readonly end_value: Decimal;
  /** Средневзвешенные вложения — база доходности. */
  readonly invested: Decimal;
  /** % от вложений и % годовых; вложений нет — null. */
  readonly return_percent: Decimal | null;
  readonly annual_percent: Decimal | null;
  readonly flags: readonly ValuationFlag[];
}

export interface SummaryLine {
  readonly instrument_id: string;
  readonly secid: string;
  readonly short_name: string;
  /** В позиции на дату отчёта; нет — продана или погашена. */
  readonly held: boolean;
  readonly totals: Readonly<Partial<Record<SummaryKey, Decimal>>>;
}

/** Отчёт о финансовом результате на дату: периоды колонками, бумаги отдельно. */
export interface ResultSummary {
  readonly portfolio_id: string;
  readonly code: string;
  readonly name: string;
  readonly date: string;
  readonly first_day: string;
  readonly portfolios: readonly string[];
  readonly waiting_since: string | null;
  readonly periods: readonly PeriodResult[];
  readonly lines: readonly SummaryLine[];
  /** Начислено и не оплачено на дату отчёта: расходы фонда и комиссии от СЧА (решение 168). */
  readonly expenses_owed: Decimal;
  readonly fees_owed: Decimal;
}

/** День графика СЧА (решение 168). */
export interface NavPoint {
  readonly date: string;
  readonly nav: Decimal;
  readonly units: Decimal;
  readonly unit_price: Decimal | null;
  /** Стоимость пая, сглаженная фильтром Калмана. */
  readonly smoothed: Decimal | null;
  /** Цена бумаги сравнения (LQDT). */
  readonly benchmark: Decimal | null;
}

/** Прогноз стоимости пая на следующий торговый день по фильтру Калмана (решение 169). */
export interface NavForecast {
  readonly date: string;
  readonly value: Decimal;
  /** ± одно стандартное отклонение: 68%; мало истории — null. */
  readonly low: Decimal | null;
  readonly high: Decimal | null;
  /** Прирост за день начисления по дате расчётов T+1; в % годовых — ниже. */
  readonly trend: Decimal;
  readonly trend_percent: Decimal;
}

/** Настройки фильтра Калмана, по которым посчитаны сглаженная и прогноз (решение 174). */
export interface NavFilter {
  /** За сколько торговых дней сглаженная наполовину догоняет скачок пая. */
  readonly half_life: Decimal;
  /** По скольким последним торговым дням считается тренд. */
  readonly trend_memory: Decimal;
  readonly q_level: Decimal;
  readonly q_trend: Decimal;
  readonly standard: boolean;
  readonly standard_half_life: Decimal;
  readonly standard_trend_memory: Decimal;
}

/** Свои настройки фильтра в днях; null — стандартные. */
export interface FilterDays {
  readonly halfLife: number;
  readonly memory: number;
}

export interface NavHistory {
  readonly fund_id: string;
  readonly code: string;
  readonly name: string;
  readonly first_day: string | null;
  readonly today: string;
  readonly waiting_since: string | null;
  readonly benchmark: string | null;
  readonly points: readonly NavPoint[];
  readonly forecast: NavForecast | null;
  readonly filter: NavFilter;
  /** Два последних дня со стоимостью пая по всей истории — для карточек «сейчас», что бы ни выбрали для графика. */
  readonly latest: readonly NavPoint[];
}

export type OperationKind =
  | 'unit_issue'
  | 'unit_redemption'
  | 'expense_accrual'
  | 'expense_payment'
  | 'cash_transfer'
  | 'security_transfer'
  | 'fee_payment'
  | 'repo_contribution';

/** Виды комиссий от СЧА (решение 21). */
export type FeeKind = 'management' | 'specdep' | 'registrar' | 'other';

export interface FeeRate {
  readonly kind: FeeKind;
  /** % годовых. */
  readonly rate: Decimal;
  readonly valid_from: string;
  readonly portfolio_id: string;
  readonly comment: string | null;
  readonly author: string;
  readonly created_at: string;
}

export interface FeeRateInput {
  readonly kind: FeeKind;
  readonly rate: string;
  readonly valid_from: string;
  readonly comment: string | null;
}

/** СЧА фонда на конец дня и её состав (design/06). */
export interface NavDay {
  readonly date: string;
  readonly nav: Decimal;
  readonly units: Decimal;
  readonly unit_price: Decimal | null;
  readonly cash: Decimal;
  readonly clean: Decimal;
  readonly accrued: Decimal;
  readonly principal_due: Decimal;
  readonly receivable: Decimal;
  readonly payable: Decimal;
  readonly claims: Decimal;
  readonly obligations: Decimal;
  readonly expenses: Decimal;
  readonly fees_owed: Decimal;
  readonly fees_today: Readonly<Partial<Record<FeeKind, Decimal>>>;
  /** Начислено и не выплачено: вид комиссии → месяц («2026-10») → сумма (решение 175). */
  readonly fees_due: Readonly<Partial<Record<FeeKind, Readonly<Record<string, Decimal>>>>>;
  /** Размещено в обратное РЕПО и привлечено в прямое — с процентами. */
  readonly repo_placed: Decimal;
  readonly repo_borrowed: Decimal;
  readonly flags: readonly ValuationFlag[];
}

export interface Nav {
  readonly fund_id: string;
  readonly code: string;
  readonly name: string;
  readonly first: string;
  readonly last: string;
  readonly waiting_since: string | null;
  readonly days: readonly NavDay[];
}

/** Виды расходов — короткий список (вопрос 94). */
export type ExpenseKind = 'specdep' | 'registrar' | 'auditor' | 'exchange_broker' | 'other';

export interface OperationVersion extends Omit<TradeVersion, 'status'> {
  readonly status: 'active' | 'cancelled';
}

export interface Operation {
  readonly id: string;
  readonly number: number;
  readonly status: 'active' | 'cancelled';
  readonly kind: OperationKind;
  readonly fund_id: string;
  readonly portfolio_id: string;
  readonly portfolio_code: string | null;
  readonly receiver_id: string | null;
  readonly receiver_code: string | null;
  readonly op_date: string;
  readonly amount: Decimal | null;
  readonly units: Decimal | null;
  readonly planned_date: string | null;
  /** Паи: расчёт отмечен этой датой (решение 42). */
  readonly settled_date: string | null;
  readonly expense_kind: ExpenseKind | null;
  readonly fee_kind: FeeKind | null;
  /** Выплата вознаграждения: последний день оплаченного месяца. */
  readonly period_end: string | null;
  /** Компенсационный взнос: сделка РЕПО; in — фонду, out — от фонда. */
  readonly trade_id: string | null;
  readonly direction: 'in' | 'out' | null;
  readonly instrument_id: string | null;
  readonly secid: string | null;
  readonly short_name: string | null;
  readonly quantity: number | null;
  readonly comment: string | null;
  readonly author: string;
  readonly created_at: string;
  readonly versions: readonly OperationVersion[];
  readonly warnings: readonly string[];
}

interface OperationBase {
  readonly op_date: string;
  readonly comment: string | null;
}

export type OperationInput =
  | (OperationBase & {
      readonly kind: 'unit_issue' | 'unit_redemption';
      readonly fund_id: string;
      readonly units: string;
      readonly amount: string;
      readonly planned_date: string;
    })
  | (OperationBase & {
      readonly kind: 'expense_accrual' | 'expense_payment';
      readonly fund_id: string;
      /** С чьего счёта платят; null — казначейский портфель (решение 122). */
      readonly portfolio_id: string | null;
      readonly expense_kind: ExpenseKind;
      readonly amount: string;
    })
  | (OperationBase & {
      readonly kind: 'cash_transfer';
      readonly portfolio_id: string;
      readonly receiver_id: string;
      readonly amount: string;
    })
  | (OperationBase & {
      readonly kind: 'fee_payment';
      readonly fund_id: string;
      readonly fee_kind: FeeKind;
      readonly period_end: string;
      readonly amount: string;
    })
  | (OperationBase & {
      readonly kind: 'security_transfer';
      readonly portfolio_id: string;
      readonly receiver_id: string;
      readonly instrument_id: string;
      readonly quantity: number;
    })
  | (OperationBase & {
      readonly kind: 'repo_contribution';
      readonly trade_id: string;
      readonly direction: 'in' | 'out';
      readonly amount: string | null;
      readonly quantity: number | null;
    });

export interface LadderMovement extends Movement {
  readonly portfolio_code: string;
  /** Сделка РЕПО: срок в торговых днях — у частей, комиссии и взносов (решение 166). */
  readonly repo_term: number | null;
}

export interface LadderDay {
  readonly date: string;
  readonly trading: boolean;
  readonly movements: readonly LadderMovement[];
  /** Меньше нуля — дефицит денег. */
  readonly cash: Decimal;
  /** На счёте депо на конец дня; меньше нуля — дефицит бумаг. */
  readonly securities: readonly { readonly instrument_id: string; readonly quantity: number }[];
}

export interface Ladder {
  readonly account_id: string;
  readonly portfolios: readonly { readonly id: string; readonly code: string; readonly name: string }[];
  /** Дни раньше — факт, с сегодня — план. */
  readonly today: string;
  /** Последний расчёт, от которого идёт прогноз. */
  readonly as_of: string | null;
  readonly waiting_since: string | null;
  readonly instruments: readonly { readonly instrument_id: string; readonly secid: string; readonly short_name: string }[];
  readonly days: readonly LadderDay[];
  /** Купоны флоатеров по прогнозу: из какой ставки посчитаны (решение 14). */
  readonly forecasts: readonly CouponForecast[];
}

export interface CouponForecast {
  readonly instrument_id: string;
  readonly date: string;
  /** На бумагу, ₽. */
  readonly coupon: Decimal;
  readonly index: 'key_rate' | 'ruonia' | 'rusfar';
  /** % годовых. */
  readonly index_value: Decimal;
  readonly margin_bp: Decimal;
  readonly capitalized: boolean;
}

export type ImportResult = 'created' | 'amended' | 'cancelled' | 'unchanged';

/** Ответ на пакет сделок (docs/api/trade-import). */
export interface ImportReport {
  readonly created: number;
  readonly amended: number;
  readonly cancelled: number;
  readonly unchanged: number;
  readonly trades: readonly {
    readonly index: number;
    readonly external_id: string;
    readonly result: ImportResult;
    readonly trade_id: string | null;
    readonly warnings: readonly string[];
  }[];
  readonly rejected: readonly {
    readonly index: number;
    readonly external_id: string;
    readonly error: string;
    readonly message: string;
  }[];
}

// --- загрузка из отчёта QUIK (решение 151) ---------------------------------------------

/** Тариф брокера на счёт: купля-продажа и РПС — % от оборота без НКД, РЕПО — % годовых. */
export interface Tariff {
  readonly outright_rate: Decimal;
  readonly repo_rate: Decimal;
  readonly rps_rate: Decimal;
  readonly valid_from: string;
  readonly comment: string | null;
  readonly author: string;
  readonly created_at: string;
}

/** Сделка отчёта QUIK: комиссия и что с ней сделала проверка или загрузка. */
export interface QuikLine {
  readonly line: number;
  readonly external_id: string;
  /** rps — переговорная сделка (решение 159). */
  readonly kind: 'outright' | 'rps' | 'repo';
  readonly code: string;
  readonly name: string;
  /** null — строку отчёта не разобрать. У РЕПО: buy — обратное, sell — прямое. */
  readonly side: Side | null;
  readonly trade_at: string | null;
  readonly quantity: number | null;
  readonly price: Decimal | null;
  /** Купля-продажа — сумма с НКД, РЕПО — сумма первой части. */
  readonly amount: Decimal | null;
  readonly fee: Decimal | null;
  readonly fee_rate: Decimal | null;
  /** null — сделка отклонена: причина в ``message``. */
  readonly result: 'created' | 'amended' | 'unchanged' | null;
  readonly trade_id: string | null;
  readonly error: string | null;
  readonly message: string | null;
  readonly warnings: readonly string[];
}

export interface QuikReport {
  readonly client_code: string | null;
  readonly period_from: string | null;
  readonly period_till: string | null;
  /** Тариф счёта на последний день сделок отчёта. */
  readonly tariff: Tariff | null;
  readonly applied: boolean;
  readonly lines: readonly QuikLine[];
  /** Бумаг нет в справочнике: пока список не пуст, отчёт не загрузить. */
  readonly new_instruments: readonly { readonly code: string; readonly name: string }[];
}

export interface QuikUpload {
  /** Файл отчёта в base64. */
  readonly file: string;
  readonly portfolio_id: string;
  /** Ставки на эту загрузку; null — по тарифу счёта на день сделки. */
  readonly outright_rate: Decimal | null;
  readonly repo_rate: Decimal | null;
  readonly rps_rate: Decimal | null;
  /** false — только проверка, ничего не записывается. */
  readonly apply: boolean;
}

// --- лимиты после сделки (design/09, часть 9.4) --------------------------------------

/** Сделка из формы — ещё не введённая; сумма у РЕПО — первой части. */
export interface LimitsTrade {
  readonly fund_id: string;
  readonly kind: TradeKind;
  /** У РЕПО: buy — обратное, sell — прямое. */
  readonly side: Side;
  readonly amount: Decimal;
  readonly instrument_id: string | null;
  readonly secid: string;
  readonly quantity: number;
}

export type LimitStatus = 'ok' | 'warning' | 'breach' | 'no_data';

export interface LimitChange {
  readonly code: string;
  readonly name: string;
  readonly label: string | null;
  readonly type: 'metric' | 'share' | 'eligible' | 'purchase';
  readonly metric: string | null;
  /** Группа бумаги сделки: эмитент, выпуск, все бумаги проверки. */
  readonly group: string | null;
  readonly before: Decimal | null;
  readonly after: Decimal | null;
  readonly before_status: LimitStatus;
  readonly after_status: LimitStatus;
  readonly maximum: Decimal | null;
  readonly minimum: Decimal | null;
  readonly reasons: readonly string[];
}

export interface WhatIf {
  readonly limit_set: { readonly version: number } | null;
  readonly calculated: boolean;
  /** Только проверки, которые сделка меняет. */
  readonly changes: readonly LimitChange[];
}

// --- справочник: признаки и рейтинги на дату (design/09) ------------------------------

export interface AgencyRating {
  readonly agency: string;
  readonly agency_name: string;
  readonly rating: string;
  /** Ступень общей шкалы. */
  readonly grade: string;
  readonly since: string;
}

export interface RatingsOn {
  /** unrated — рейтинга нет; unknown — рейтинг ещё не вводили. */
  readonly status: 'rated' | 'unrated' | 'unknown';
  readonly ratings: readonly AgencyRating[];
}

export interface Classifier {
  readonly id: string;
  readonly name: string;
  readonly target: 'instrument' | 'issuer';
  readonly values: readonly { readonly id: string; readonly name: string }[];
}

export interface InstrumentAttributes {
  readonly id: string;
  readonly issuer_id: string | null;
  readonly coupon_kind: 'fixed' | 'floater' | 'unknown' | null;
  readonly nominal_indexation: 'none' | 'ruonia' | 'unknown';
  /** Классификатор → значение. */
  readonly classes: Readonly<Record<string, string>>;
  readonly ratings: RatingsOn;
}

export interface IssuerAttributes {
  readonly id: string;
  readonly name: string;
  readonly classes: Readonly<Record<string, string>>;
  readonly ratings: RatingsOn;
}

export interface Attributes {
  readonly date: string;
  readonly classifiers: readonly Classifier[];
  readonly instruments: readonly InstrumentAttributes[];
  readonly issuers: readonly IssuerAttributes[];
}

/** Общая шкала рейтингов: ступени от высшей к низшей. */
export interface RatingScale {
  readonly grades: readonly string[];
}

const BASE = '/api/booking';

/** Вызовы API сделок; портфели — из сервиса портфелей, бумаги — из справочника. */
export function bookingApi(client: ApiClient) {
  return {
    portfolios: () => client.get<Portfolio[]>('/api/portfolio/portfolios'),
    instruments: () => client.get<Instrument[]>('/api/refdata/instruments'),
    accounts: () => client.get<Account[]>('/api/portfolio/accounts'),
    defaults: (instrumentId: string, tradeDate: string) =>
      client.get<Defaults>(
        `${BASE}/trade-defaults${query({ instrument_id: instrumentId, trade_date: tradeDate })}`,
      ),
    /** Сделки за период с ``from`` по ``till`` включительно (решение 161). */
    trades: (portfolioId: string, from: string, till: string) =>
      client.get<Trade[]>(`${BASE}/trades${query({ portfolio_id: portfolioId, from, till })}`),
    trade: (id: string) => client.get<Trade>(`${BASE}/trades/${id}`),
    enter: (body: TradeInput) => client.post<Trade>(`${BASE}/trades`, body),
    amend: (id: string, body: TradeInput) => client.post<Trade>(`${BASE}/trades/${id}/versions`, body),
    cancel: (id: string, comment: string) =>
      client.post<Trade>(`${BASE}/trades/${id}/cancel`, { comment }),
    confirm: (id: string, comment: string) =>
      client.post<Trade>(`${BASE}/trades/${id}/confirm`, { comment: comment || null }),
    positions: (portfolioId: string, date: string) =>
      client.get<Positions>(`${BASE}/positions${query({ portfolio_id: portfolioId, date })}`),
    results: (portfolioId: string, first: string, last: string) =>
      client.get<Results>(`${BASE}/results${query({ portfolio_id: portfolioId, from: first, till: last })}`),
    /** Отчёт о результате на дату: периоды до неё и свой период ``from``–``till`` (решение 167). */
    resultSummary: (portfolioId: string, date: string, custom: { from: string; till: string } | null) =>
      client.get<ResultSummary>(
        `${BASE}/results/summary${query({ portfolio_id: portfolioId, date, from: custom?.from, till: custom?.till })}`,
      ),
    nav: (fundId: string, first: string, last: string) =>
      client.get<Nav>(`${BASE}/nav${query({ fund_id: fundId, from: first, till: last })}`),
    /** Стоимость пая и СЧА с ``from`` по ``till`` (без них — вся история), Калман и LQDT (решение 168). */
    navHistory: (fundId: string, from: string | undefined, till: string | undefined, filter: FilterDays | null) =>
      client.get<NavHistory>(`${BASE}/nav/history${query({ fund_id: fundId, from, till, ...filterQuery(filter) })}`),
    navWorkbook: (fundId: string, from: string | undefined, till: string | undefined, filter: FilterDays | null) =>
      client.blob(`${BASE}/nav/history.xlsx${query({ fund_id: fundId, from, till, ...filterQuery(filter) })}`),
    feeRates: (fundId: string) => client.get<FeeRate[]>(`${BASE}/funds/${fundId}/fee-rates`),
    setFeeRate: (fundId: string, body: FeeRateInput) =>
      client.post<FeeRate[]>(`${BASE}/funds/${fundId}/fee-rates`, body),
    operations: (portfolioId: string) =>
      client.get<Operation[]>(`${BASE}/operations${query({ portfolio_id: portfolioId })}`),
    operation: (id: string) => client.get<Operation>(`${BASE}/operations/${id}`),
    enterOperation: (body: OperationInput) => client.post<Operation>(`${BASE}/operations`, body),
    /** Исправление — новая версия: вид и фонд прежние, ``comment`` — причина (решение 175). */
    amendOperation: (id: string, body: OperationInput) =>
      client.post<Operation>(`${BASE}/operations/${id}/amend`, body),
    settleOperation: (id: string, settledDate: string) =>
      client.post<Operation>(`${BASE}/operations/${id}/settle`, { settled_date: settledDate }),
    cancelOperation: (id: string, comment: string) =>
      client.post<Operation>(`${BASE}/operations/${id}/cancel`, { comment }),
    /** Пакет — как в файле: форму проверяет сервис по спецификации. */
    importTrades: (batch: unknown) => client.post<ImportReport>(`${BASE}/feed/v1/trades`, batch),
    importQuik: (body: QuikUpload) => client.post<QuikReport>(`${BASE}/imports/quik`, body),
    /** План по расчётам с даты ``from``; без неё — с сегодня (решение 161). */
    ladder: (accountId: string, from?: string) =>
      client.get<Ladder>(`${BASE}/ladder${query({ account_id: accountId, from })}`),
    limitsCheck: (trade: LimitsTrade) => client.post<WhatIf>('/api/limits/check', trade),
    /** Классификаторы и рейтинги бумаг и эмитентов на дату — для колонок позиций. */
    attributes: (date: string) => client.get<Attributes>(`/api/refdata/attributes${query({ date })}`),
    ratingScale: () => client.get<RatingScale>('/api/refdata/ratings/scale'),
  };
}

export type BookingApi = ReturnType<typeof bookingApi>;

function filterQuery(filter: FilterDays | null): Record<string, string | undefined> {
  return filter === null
    ? {}
    : { half_life: String(filter.halfLife), trend_memory: String(filter.memory) };
}

function query(params: Record<string, string | undefined>): string {
  const given = Object.entries(params).filter((entry): entry is [string, string] => entry[1] !== undefined);
  return `?${new URLSearchParams(given).toString()}`;
}
