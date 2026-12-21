import React, { useEffect, useId, useRef, useState } from 'react';
import { Compass, Globe, Info, Plus, Repeat, RotateCcw, Settings, SlidersHorizontal, Trash2, X } from 'lucide-react';
import {
  CURRENCY_META,
  CountryGroupConfigItem,
  CurrencyCode,
  PlanningAssumptionsConfig,
  SUPPORTED_CURRENCIES,
  SettingsSectionId,
  TabId,
  UserProfileConfig,
  isCurrencyCode,
} from '../types';
import { errMsg } from '../lib/format';
import { getWithdrawalStrategyGuide } from './planning/strategyGuides';

export type ProfileSaveSection =
  | 'general'
  | 'planning_assumptions'
  | 'swap_pairs'
  | 'country_groups';

export interface SettingsDialogProps {
  open: boolean;
  initialSection: SettingsSectionId;
  profile: UserProfileConfig | null;
  dataMode: 'demo' | 'live';
  canEdit: boolean;
  onClose: () => void;
  onSaveSection: (section: ProfileSaveSection, payload: Record<string, unknown>) => Promise<boolean>;
  onSaveError?: (message: string) => void;
  onNavigateTab: (tab: TabId) => void;
}

const DEFAULT_PLANNING_ASSUMPTIONS: PlanningAssumptionsConfig = {
  birth_date: null,
  current_age: 42,
  retirement_age: 55,
  life_expectancy: 92,
  annual_spend: 90000,
  annual_spend_currency: 'USD',
  expected_equity_return_real: 0.055,
  expected_bond_return_real: 0.018,
  equity_volatility: 0.16,
  bond_volatility: 0.06,
  inflation_rate: 0.025,
  withdrawal_strategy: 'guardrails',
  social_security_age: 67,
  social_security_annual_usd: 28000,
  eu_pension_age: 65,
  eu_pension_annual_eur: 14000,
  rental_vacancy_rate: 0.05,
  rental_maintenance_pct: 0.08,
  rental_capex_pct: 0.05,
  rental_management_fee_pct: 0.0,
  rental_real_growth_rate: 0.0,
  effective_income_tax_rate: 0.22,
  capital_gains_tax_rate: 0.15,
};

const DEFAULT_SWAP_PAIRS: Record<string, string[]> = {
  VOO: ['RSP', 'XLG'],
  SPY: ['RSP', 'XLG'],
  VTI: ['ITOT', 'SCHB'],
  ITOT: ['VTI', 'SCHB'],
  SCHB: ['VTI', 'ITOT'],
  QQQ: ['VGT', 'XLK', 'FTEC'],
  VUG: ['SCHG', 'IWF', 'VOOG'],
  SCHG: ['VUG', 'IWF', 'VOOG'],
  VBR: ['AVUV', 'IWN', 'SLYV'],
  VTWO: ['VB', 'IJR', 'SCHA'],
  XLE: ['VDE', 'FENY'],
  VEA: ['IXUS', 'IEFA'],
  VGK: ['IEUR', 'EZU'],
  VNQ: ['SCHH', 'IYR'],
  BND: ['AGG', 'SCHZ'],
};

const DEFAULT_COUNTRY_GROUPS: Record<string, CountryGroupConfigItem> = {
  US: { label: 'United States', expected_ip_countries: ['US'] },
  ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
  GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
};

const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const GROUP_CODE_RE = /^[A-Z0-9_-]{1,16}$/;
const ISO_COUNTRY_RE = /^[A-Z]{2}$/;

/** Compute completed age in years from an ISO YYYY-MM-DD birth date, or null if invalid. */
export function computeAgeFromBirthDate(birthDate: string, asOf?: Date): number | null {
  const trimmed = birthDate.trim();
  if (!ISO_DATE_RE.test(trimmed)) return null;
  const [yStr, mStr, dStr] = trimmed.split('-');
  const y = Number(yStr);
  const m = Number(mStr);
  const d = Number(dStr);
  const dob = new Date(y, m - 1, d);
  if (dob.getFullYear() !== y || dob.getMonth() !== m - 1 || dob.getDate() !== d) {
    return null;
  }
  const today = asOf ?? new Date();
  const todayY = today.getFullYear();
  const todayM = today.getMonth() + 1;
  const todayD = today.getDate();
  if (y > todayY || (y === todayY && (m > todayM || (m === todayM && d > todayD)))) {
    return null;
  }
  return todayY - y - (todayM < m || (todayM === m && todayD < d) ? 1 : 0);
}

function formatPctInput(decimal: number | undefined | null, fallback = 0): string {
  const safe = typeof decimal === 'number' && Number.isFinite(decimal) ? decimal : fallback;
  const pct = Number((safe * 100).toFixed(4));
  return String(pct === 0 ? 0 : pct);
}

function pctToDecimal(pct: number): number {
  const d = Number((pct / 100).toFixed(6));
  return d === 0 ? 0 : d;
}

function parseStrictFinite(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

function parseStrictInt(raw: string): number | null {
  const n = parseStrictFinite(raw);
  if (n === null || !Number.isInteger(n)) return null;
  return n;
}

interface SwapRowDraft {
  id: number;
  ticker: string;
  replacements: string;
}

interface GroupRowDraft {
  id: number;
  code: string;
  label: string;
  expectedIps: string;
  lockedGlobal: boolean;
}

const SECTION_TABS: Array<{ id: SettingsSectionId; label: string; icon: React.ReactNode }> = [
  { id: 'general', label: 'General & Sync', icon: <SlidersHorizontal size={13} aria-hidden="true" /> },
  { id: 'planning', label: 'Planning & Retirement', icon: <Compass size={13} aria-hidden="true" /> },
  { id: 'swap_pairs', label: 'Tax & Swap Pairs', icon: <Repeat size={13} aria-hidden="true" /> },
  { id: 'country_groups', label: 'VPN Country Groups', icon: <Globe size={13} aria-hidden="true" /> },
];

export const SettingsDialog: React.FC<SettingsDialogProps> = ({
  open,
  initialSection,
  profile,
  dataMode,
  canEdit,
  onClose,
  onSaveSection,
  onSaveError,
  onNavigateTab,
}) => {
  const titleId = useId();
  const strategySelectId = useId();
  const strategyHintId = useId();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const nextRowIdRef = useRef<number>(1);
  const wasOpenRef = useRef<boolean>(false);
  const hydratedProfileRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const savingRef = useRef<boolean>(false);
  const openRef = useRef<boolean>(open);
  openRef.current = open;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const onSaveErrorRef = useRef(onSaveError);
  onSaveErrorRef.current = onSaveError;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [section, setSection] = useState<SettingsSectionId>(initialSection);
  const sectionRef = useRef<SettingsSectionId>(section);
  sectionRef.current = section;
  const [saving, setSaving] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [savedMsg, setSavedMsg] = useState<string | null>(null);

  // General & Sync form state
  const [baseCurrency, setBaseCurrency] = useState<CurrencyCode>('USD');
  const [secondaryCurrency, setSecondaryCurrency] = useState<CurrencyCode>('EUR');
  const [taxResidencyPack, setTaxResidencyPack] = useState<'US' | 'ES' | 'US_ES' | 'EU_GENERIC'>('US_ES');
  const [ipPreflightEnabled, setIpPreflightEnabled] = useState<boolean>(true);
  const [syncCadenceHours, setSyncCadenceHours] = useState<string>('24');

  // Planning & Retirement form state
  const [birthDate, setBirthDate] = useState<string>('');
  const [currentAge, setCurrentAge] = useState<string>('42');
  const [retirementAge, setRetirementAge] = useState<string>('55');
  const [lifeExpectancy, setLifeExpectancy] = useState<string>('92');
  const [annualSpend, setAnnualSpend] = useState<string>('90000');
  const [annualSpendCurrency, setAnnualSpendCurrency] = useState<CurrencyCode>('USD');
  const [withdrawalStrategy, setWithdrawalStrategy] = useState<'fixed_real' | 'guardrails' | 'vpw'>('guardrails');
  const [equityReturnPct, setEquityReturnPct] = useState<string>('5.5');
  const [bondReturnPct, setBondReturnPct] = useState<string>('1.8');
  const [equityVolPct, setEquityVolPct] = useState<string>('16');
  const [bondVolPct, setBondVolPct] = useState<string>('6');
  const [inflationPct, setInflationPct] = useState<string>('2.5');
  const [ssAge, setSsAge] = useState<string>('67');
  const [ssAnnualUsd, setSsAnnualUsd] = useState<string>('28000');
  const [euPensionAge, setEuPensionAge] = useState<string>('65');
  const [euPensionAnnualEur, setEuPensionAnnualEur] = useState<string>('14000');
  const [rentalVacancyPct, setRentalVacancyPct] = useState<string>('5');
  const [rentalMaintenancePct, setRentalMaintenancePct] = useState<string>('8');
  const [rentalCapexPct, setRentalCapexPct] = useState<string>('5');
  const [rentalMgmtFeePct, setRentalMgmtFeePct] = useState<string>('0');
  const [rentalRealGrowthPct, setRentalRealGrowthPct] = useState<string>('0');
  const [incomeTaxPct, setIncomeTaxPct] = useState<string>('22');
  const [capGainsTaxPct, setCapGainsTaxPct] = useState<string>('15');

  // Swap Pairs form state
  const [swapRows, setSwapRows] = useState<SwapRowDraft[]>([]);

  // Country Groups form state
  const [groupRows, setGroupRows] = useState<GroupRowDraft[]>([]);

  const hydrateFromProfile = (p: UserProfileConfig | null) => {
    setBaseCurrency(p?.base_currency ?? 'USD');
    setSecondaryCurrency(p?.secondary_currency ?? 'EUR');
    setTaxResidencyPack(p?.tax_residency_pack ?? 'US_ES');
    setIpPreflightEnabled(p?.ip_preflight_enabled ?? true);
    setSyncCadenceHours(String(p?.default_sync_cadence_hours ?? 24));

    const pa = p?.planning_assumptions ?? DEFAULT_PLANNING_ASSUMPTIONS;
    setBirthDate(pa.birth_date ?? '');
    setCurrentAge(String(pa.current_age));
    setRetirementAge(String(pa.retirement_age));
    setLifeExpectancy(String(pa.life_expectancy));
    setAnnualSpend(String(pa.annual_spend ?? DEFAULT_PLANNING_ASSUMPTIONS.annual_spend));
    setAnnualSpendCurrency(
      isCurrencyCode(pa.annual_spend_currency)
        ? pa.annual_spend_currency
        : DEFAULT_PLANNING_ASSUMPTIONS.annual_spend_currency,
    );
    setWithdrawalStrategy(pa.withdrawal_strategy);
    setEquityReturnPct(formatPctInput(pa.expected_equity_return_real, DEFAULT_PLANNING_ASSUMPTIONS.expected_equity_return_real));
    setBondReturnPct(formatPctInput(pa.expected_bond_return_real, DEFAULT_PLANNING_ASSUMPTIONS.expected_bond_return_real));
    setEquityVolPct(formatPctInput(pa.equity_volatility, DEFAULT_PLANNING_ASSUMPTIONS.equity_volatility));
    setBondVolPct(formatPctInput(pa.bond_volatility, DEFAULT_PLANNING_ASSUMPTIONS.bond_volatility));
    setInflationPct(formatPctInput(pa.inflation_rate, DEFAULT_PLANNING_ASSUMPTIONS.inflation_rate));
    setSsAge(String(pa.social_security_age));
    setSsAnnualUsd(String(pa.social_security_annual_usd));
    setEuPensionAge(String(pa.eu_pension_age));
    setEuPensionAnnualEur(String(pa.eu_pension_annual_eur));
    setRentalVacancyPct(formatPctInput(pa.rental_vacancy_rate, 0.05));
    setRentalMaintenancePct(formatPctInput(pa.rental_maintenance_pct, 0.08));
    setRentalCapexPct(formatPctInput(pa.rental_capex_pct, 0.05));
    setRentalMgmtFeePct(formatPctInput(pa.rental_management_fee_pct, 0.0));
    setRentalRealGrowthPct(formatPctInput(pa.rental_real_growth_rate, 0.0));
    setIncomeTaxPct(formatPctInput(pa.effective_income_tax_rate, 0.22));
    setCapGainsTaxPct(formatPctInput(pa.capital_gains_tax_rate, 0.15));

    const pairs = p?.swap_pairs ?? DEFAULT_SWAP_PAIRS;
    setSwapRows(
      Object.entries(pairs).map(([ticker, repls]) => ({
        id: nextRowIdRef.current++,
        ticker,
        replacements: repls.join(', '),
      })),
    );

    const groups = p?.country_groups ?? DEFAULT_COUNTRY_GROUPS;
    setGroupRows(
      Object.entries(groups).map(([code, cfg]) => ({
        id: nextRowIdRef.current++,
        code,
        label: cfg.label,
        expectedIps: cfg.expected_ip_countries.join(', '),
        lockedGlobal: code.trim().toUpperCase() === 'GLOBAL',
      })),
    );
  };

  // Initialize section & form drafts only on closed -> open transition (or first profile load while open),
  // never snapping back to initialSection or wiping savedMsg when profile updates after a save.
  useEffect(() => {
    if (!open) {
      wasOpenRef.current = false;
      hydratedProfileRef.current = false;
      return;
    }
    if (!wasOpenRef.current) {
      wasOpenRef.current = true;
      setSection(initialSection);
      setErrorMsg(null);
      setSavedMsg(null);
      hydrateFromProfile(profile);
      hydratedProfileRef.current = Boolean(profile);
      return;
    }
    if (profile && !hydratedProfileRef.current) {
      hydrateFromProfile(profile);
      hydratedProfileRef.current = true;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialSection, profile]);

  // Synchronize native <dialog> top-layer modal open/close state
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    if (open) {
      if (!dialog.open) {
        if (typeof dialog.showModal === 'function') {
          dialog.showModal();
        } else {
          dialog.setAttribute('open', '');
        }
      }
    } else if (dialog.open) {
      if (typeof dialog.close === 'function') {
        dialog.close();
      } else {
        dialog.removeAttribute('open');
      }
    }
  }, [open]);

  // Native close event + light-dismiss fallback for browsers lacking <dialog closedby="any">
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;

    const handleClose = () => {
      dialog.returnValue = '';
      onCloseRef.current();
    };
    dialog.addEventListener('close', handleClose);

    const supportsClosedBy =
      typeof HTMLDialogElement !== 'undefined' && 'closedBy' in HTMLDialogElement.prototype;

    if (supportsClosedBy) {
      return () => {
        dialog.removeEventListener('close', handleClose);
      };
    }

    const isOutside = (e: PointerEvent): boolean => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    const handlePointerDown = (e: PointerEvent) => {
      pressedOutside = e.target === dialog && isOutside(e);
    };
    const handlePointerUp = (e: PointerEvent) => {
      if (pressedOutside && e.target === dialog && isOutside(e)) {
        if (typeof dialog.close === 'function') {
          dialog.close();
        } else {
          dialog.removeAttribute('open');
          onCloseRef.current();
        }
      }
      pressedOutside = false;
    };
    dialog.addEventListener('pointerdown', handlePointerDown);
    dialog.addEventListener('pointerup', handlePointerUp);

    return () => {
      dialog.removeEventListener('close', handleClose);
      dialog.removeEventListener('pointerdown', handlePointerDown);
      dialog.removeEventListener('pointerup', handlePointerUp);
    };
  }, []);

  const requestClose = () => {
    const dialog = dialogRef.current;
    if (dialog && dialog.open && typeof dialog.close === 'function') {
      dialog.close();
    } else {
      if (dialog) dialog.removeAttribute('open');
      onClose();
    }
  };

  const derivedBirthAge = birthDate.trim() ? computeAgeFromBirthDate(birthDate) : null;
  const canSave = canEdit && profile !== null && !saving;

  const runSave = async (
    submitSection: SettingsSectionId,
    apiSection: ProfileSaveSection,
    payload: Record<string, unknown>,
    successMessage: string,
  ) => {
    savingRef.current = true;
    setSaving(true);
    try {
      const applied = await onSaveSection(apiSection, payload);
      if (mountedRef.current && applied && openRef.current && sectionRef.current === submitSection) {
        setSavedMsg(successMessage);
      }
    } catch (err) {
      if (mountedRef.current) {
        const msg = errMsg(err);
        if (openRef.current && sectionRef.current === submitSection) {
          setErrorMsg(msg);
        } else {
          onSaveErrorRef.current?.(`Could not save settings: ${msg}`);
        }
      }
    } finally {
      if (mountedRef.current) {
        savingRef.current = false;
        setSaving(false);
      }
    }
  };

  const handleSaveGeneral = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || !profile || savingRef.current) return;
    setErrorMsg(null);
    setSavedMsg(null);
    const cadence = parseStrictInt(syncCadenceHours);
    if (cadence === null || cadence < 1 || cadence > 720) {
      setErrorMsg('Default sync cadence must be a whole number between 1 and 720 hours.');
      return;
    }
    await runSave(
      'general',
      'general',
      {
        base_currency: baseCurrency,
        secondary_currency: secondaryCurrency,
        tax_residency_pack: taxResidencyPack,
        ip_preflight_enabled: ipPreflightEnabled,
        default_sync_cadence_hours: cadence,
      },
      'General & sync settings saved.',
    );
  };

  const handleSavePlanning = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || !profile || savingRef.current) return;
    setErrorMsg(null);
    setSavedMsg(null);

    const trimmedDob = birthDate.trim();
    let effectiveAge: number;
    if (trimmedDob) {
      const computed = computeAgeFromBirthDate(trimmedDob);
      if (computed === null) {
        setErrorMsg('Birthday must be a valid past date in YYYY-MM-DD format.');
        return;
      }
      if (computed < 18 || computed > 100) {
        setErrorMsg(`Birthday implies age ${computed}, which must be between 18 and 100.`);
        return;
      }
      effectiveAge = computed;
    } else {
      const parsedAge = parseStrictInt(currentAge);
      if (parsedAge === null || parsedAge < 18 || parsedAge > 100) {
        setErrorMsg('Current age must be a whole number between 18 and 100.');
        return;
      }
      effectiveAge = parsedAge;
    }

    const retAge = parseStrictInt(retirementAge);
    if (retAge === null || retAge < 25 || retAge > 100) {
      setErrorMsg('Retirement age must be a whole number between 25 and 100.');
      return;
    }
    if (retAge < effectiveAge) {
      setErrorMsg(`Retirement age (${retAge}) must be greater than or equal to current age (${effectiveAge}).`);
      return;
    }

    const lifeExp = parseStrictInt(lifeExpectancy);
    if (lifeExp === null || lifeExp < 50 || lifeExp > 120) {
      setErrorMsg('Life expectancy must be a whole number between 50 and 120.');
      return;
    }
    if (lifeExp <= retAge) {
      setErrorMsg(`Life expectancy (${lifeExp}) must be strictly greater than retirement age (${retAge}).`);
      return;
    }

    const parsedAnnualSpend = parseStrictFinite(annualSpend);
    if (parsedAnnualSpend === null || parsedAnnualSpend < 0 || parsedAnnualSpend > 1e11) {
      setErrorMsg('Annual spend must be between 0 and 100,000,000,000.');
      return;
    }

    const eqRet = parseStrictFinite(equityReturnPct);
    const bondRet = parseStrictFinite(bondReturnPct);
    const eqVol = parseStrictFinite(equityVolPct);
    const bondVol = parseStrictFinite(bondVolPct);
    const infl = parseStrictFinite(inflationPct);
    if (eqRet === null || eqRet < -5 || eqRet > 20) {
      setErrorMsg('Expected equity real return must be between -5% and 20%.');
      return;
    }
    if (bondRet === null || bondRet < -5 || bondRet > 15) {
      setErrorMsg('Expected bond real return must be between -5% and 15%.');
      return;
    }
    if (eqVol === null || eqVol < 1 || eqVol > 60) {
      setErrorMsg('Equity volatility must be between 1% and 60%.');
      return;
    }
    if (bondVol === null || bondVol < 0.5 || bondVol > 30) {
      setErrorMsg('Bond volatility must be between 0.5% and 30%.');
      return;
    }
    if (infl === null || infl < 0 || infl > 15) {
      setErrorMsg('Inflation rate must be between 0% and 15%.');
      return;
    }

    const parsedSsAge = parseStrictInt(ssAge);
    const parsedSsUsd = parseStrictFinite(ssAnnualUsd);
    const parsedEuAge = parseStrictInt(euPensionAge);
    const parsedEuEur = parseStrictFinite(euPensionAnnualEur);
    if (parsedSsAge === null || parsedSsAge < 62 || parsedSsAge > 75) {
      setErrorMsg('Social Security claim age must be between 62 and 75.');
      return;
    }
    if (parsedSsUsd === null || parsedSsUsd < 0) {
      setErrorMsg('Social Security annual benefit must be >= 0.');
      return;
    }
    if (parsedEuAge === null || parsedEuAge < 55 || parsedEuAge > 75) {
      setErrorMsg('EU pension claim age must be between 55 and 75.');
      return;
    }
    if (parsedEuEur === null || parsedEuEur < 0) {
      setErrorMsg('EU pension annual benefit must be >= 0.');
      return;
    }

    const parsedRentalVac = parseStrictFinite(rentalVacancyPct);
    const parsedRentalMaint = parseStrictFinite(rentalMaintenancePct);
    const parsedRentalCapex = parseStrictFinite(rentalCapexPct);
    const parsedRentalMgmt = parseStrictFinite(rentalMgmtFeePct);
    const parsedRentalGrowth = parseStrictFinite(rentalRealGrowthPct);
    const parsedIncTax = parseStrictFinite(incomeTaxPct);
    const parsedCgTax = parseStrictFinite(capGainsTaxPct);

    if (parsedRentalVac === null || parsedRentalVac < 0 || parsedRentalVac > 50) {
      setErrorMsg('Rental vacancy rate must be between 0% and 50%.');
      return;
    }
    if (parsedRentalMaint === null || parsedRentalMaint < 0 || parsedRentalMaint > 50) {
      setErrorMsg('Rental maintenance & repairs reserve must be between 0% and 50%.');
      return;
    }
    if (parsedRentalCapex === null || parsedRentalCapex < 0 || parsedRentalCapex > 50) {
      setErrorMsg('Rental CapEx reserve must be between 0% and 50%.');
      return;
    }
    if (parsedRentalMgmt === null || parsedRentalMgmt < 0 || parsedRentalMgmt > 30) {
      setErrorMsg('Rental management fee fallback must be between 0% and 30%.');
      return;
    }
    if (parsedRentalGrowth === null || parsedRentalGrowth < -5 || parsedRentalGrowth > 10) {
      setErrorMsg('Rental real rent growth must be between -5% and 10%.');
      return;
    }
    if (parsedIncTax === null || parsedIncTax < 0 || parsedIncTax > 60) {
      setErrorMsg('Estimated income tax rate must be between 0% and 60%.');
      return;
    }
    if (parsedCgTax === null || parsedCgTax < 0 || parsedCgTax > 50) {
      setErrorMsg('Estimated capital gains tax rate must be between 0% and 50%.');
      return;
    }

    await runSave(
      'planning',
      'planning_assumptions',
      {
        birth_date: trimmedDob || null,
        current_age: effectiveAge,
        retirement_age: retAge,
        life_expectancy: lifeExp,
        annual_spend: parsedAnnualSpend,
        annual_spend_currency: annualSpendCurrency,
        withdrawal_strategy: withdrawalStrategy,
        expected_equity_return_real: pctToDecimal(eqRet),
        expected_bond_return_real: pctToDecimal(bondRet),
        equity_volatility: pctToDecimal(eqVol),
        bond_volatility: pctToDecimal(bondVol),
        inflation_rate: pctToDecimal(infl),
        social_security_age: parsedSsAge,
        social_security_annual_usd: parsedSsUsd,
        eu_pension_age: parsedEuAge,
        eu_pension_annual_eur: parsedEuEur,
        rental_vacancy_rate: pctToDecimal(parsedRentalVac),
        rental_maintenance_pct: pctToDecimal(parsedRentalMaint),
        rental_capex_pct: pctToDecimal(parsedRentalCapex),
        rental_management_fee_pct: pctToDecimal(parsedRentalMgmt),
        rental_real_growth_rate: pctToDecimal(parsedRentalGrowth),
        effective_income_tax_rate: pctToDecimal(parsedIncTax),
        capital_gains_tax_rate: pctToDecimal(parsedCgTax),
      },
      'Planning & retirement assumptions saved.',
    );
  };

  const handleSaveSwapPairs = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || !profile || savingRef.current) return;
    setErrorMsg(null);
    setSavedMsg(null);

    const pairs: Record<string, string[]> = {};
    for (const row of swapRows) {
      const cleanTicker = row.ticker.trim().toUpperCase();
      if (!cleanTicker) {
        setErrorMsg('Every swap pair row must have a source ticker.');
        return;
      }
      if (cleanTicker in pairs) {
        setErrorMsg(`Duplicate swap pair ticker "${cleanTicker}".`);
        return;
      }
      const repls = row.replacements
        .split(',')
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      const uniqueRepls = Array.from(new Set(repls));
      if (uniqueRepls.length === 0) {
        setErrorMsg(`Ticker "${cleanTicker}" needs at least one replacement ticker.`);
        return;
      }
      if (uniqueRepls.includes(cleanTicker)) {
        setErrorMsg(`Ticker "${cleanTicker}" cannot list itself as a replacement.`);
        return;
      }
      pairs[cleanTicker] = uniqueRepls;
    }

    await runSave('swap_pairs', 'swap_pairs', { pairs }, 'Tax-loss harvesting swap pairs saved.');
  };

  const handleSaveCountryGroups = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || !profile || savingRef.current) return;
    setErrorMsg(null);
    setSavedMsg(null);

    const groups: Record<string, CountryGroupConfigItem> = {};
    for (const row of groupRows) {
      const cleanCode = row.code.trim().toUpperCase();
      if (!GROUP_CODE_RE.test(cleanCode)) {
        setErrorMsg(`Invalid country group code "${row.code}". Use 1–16 letters, digits, "_" or "-".`);
        return;
      }
      if (cleanCode in groups) {
        setErrorMsg(`Duplicate country group code "${cleanCode}".`);
        return;
      }
      const cleanLabel = row.label.trim();
      if (!cleanLabel) {
        setErrorMsg(`Country group "${cleanCode}" requires a label.`);
        return;
      }
      const ips =
        cleanCode === 'GLOBAL'
          ? []
          : Array.from(
              new Set(
                row.expectedIps
                  .split(',')
                  .map((s) => s.trim().toUpperCase())
                  .filter(Boolean),
              ),
            );
      for (const ip of ips) {
        if (!ISO_COUNTRY_RE.test(ip)) {
          setErrorMsg(`Invalid ISO country code "${ip}" in group "${cleanCode}". Use 2-letter codes (e.g. US, ES).`);
          return;
        }
      }
      groups[cleanCode] = { label: cleanLabel, expected_ip_countries: ips };
    }
    if (!('GLOBAL' in groups)) {
      setErrorMsg('Country group "GLOBAL" is required.');
      return;
    }

    await runSave('country_groups', 'country_groups', { groups }, 'VPN country groups saved.');
  };

  const switchSection = (nextSection: SettingsSectionId) => {
    setSection(nextSection);
    setErrorMsg(null);
    setSavedMsg(null);
  };

  const handleSectionTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight') nextIdx = (idx + 1) % SECTION_TABS.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + SECTION_TABS.length) % SECTION_TABS.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = SECTION_TABS.length - 1;
    if (nextIdx === null) return;
    e.preventDefault();
    const nextTab = SECTION_TABS[nextIdx];
    switchSection(nextTab.id);
    tabRefs.current[nextIdx]?.focus();
  };

  return (
    <dialog
      ref={dialogRef}
      className="fp-settings-dialog"
      aria-labelledby={titleId}
      data-testid="settings-dialog"
      {...({ closedby: 'any' } as Record<string, string>)}
    >
      {open && (
      <div className="fp-settings-shell">
        <div className="fp-settings-header">
          <div className="fp-settings-title-wrap">
            <Settings size={16} aria-hidden="true" />
            <h1 id={titleId} className="fp-settings-title">
              Settings &amp; Assumptions
            </h1>
          </div>
          <button
            type="button"
            className="fp-btn"
            aria-label="Close settings"
            onClick={requestClose}
          >
            <X size={14} aria-hidden="true" />
          </button>
        </div>

        {dataMode === 'demo' && (
          <div className="fp-alert fp-alert--info" role="status" data-testid="settings-demo-notice">
            <Info size={14} aria-hidden="true" />
            <span>
              Demo Mode is active. Saved changes apply only to the isolated demo profile and will not modify your live{' '}
              <code>profile.yaml</code>.
            </span>
          </div>
        )}

        {profile === null && (
          <div className="fp-alert fp-alert--warn" role="status" data-testid="settings-profile-unloaded">
            <Info size={14} aria-hidden="true" />
            <span>
              Profile settings have not loaded yet. Refresh the dashboard before editing or saving to avoid overwriting{' '}
              <code>profile.yaml</code>.
            </span>
          </div>
        )}

        <div className="fp-settings-nav" role="tablist" aria-label="Settings Sections">
          {SECTION_TABS.map((t, idx) => (
            <button
              key={t.id}
              ref={(el) => {
                tabRefs.current[idx] = el;
              }}
              id={`fp-settings-tab-${t.id}`}
              type="button"
              role="tab"
              tabIndex={section === t.id ? 0 : -1}
              aria-selected={section === t.id}
              aria-controls={`fp-settings-panel-${t.id}`}
              className={`fp-settings-nav-btn ${section === t.id ? 'fp-settings-nav-btn--active' : ''}`}
              onClick={() => switchSection(t.id)}
              onKeyDown={(e) => handleSectionTabKeyDown(e, idx)}
            >
              {t.icon}
              {t.label}
            </button>
          ))}
        </div>

        <div
          id={`fp-settings-panel-${section}`}
          role="tabpanel"
          aria-labelledby={`fp-settings-tab-${section}`}
          className="fp-settings-body"
        >
          {errorMsg && (
            <div className="fp-alert fp-alert--danger" role="alert" data-testid="settings-error">
              {errorMsg}
            </div>
          )}
          {savedMsg && (
            <div className="fp-alert fp-alert--ok" role="status" data-testid="settings-saved">
              {savedMsg}
            </div>
          )}

          {section === 'general' && (
            <form className="fp-settings-form" noValidate onSubmit={handleSaveGeneral} data-testid="settings-form-general">
              <div className="fp-settings-grid">
                <label className="fp-field">
                  <span className="fp-field-label">Default Base Currency</span>
                  <select
                    className="fp-input"
                    value={baseCurrency}
                    onChange={(e) => setBaseCurrency(e.target.value as CurrencyCode)}
                  >
                    {SUPPORTED_CURRENCIES.map((ccy) => (
                      <option key={ccy} value={ccy}>
                        {CURRENCY_META[ccy].label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="fp-field">
                  <span className="fp-field-label">Secondary Currency</span>
                  <select
                    className="fp-input"
                    value={secondaryCurrency}
                    onChange={(e) => setSecondaryCurrency(e.target.value as CurrencyCode)}
                  >
                    {SUPPORTED_CURRENCIES.map((ccy) => (
                      <option key={ccy} value={ccy}>
                        {CURRENCY_META[ccy].label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="fp-field">
                  <span className="fp-field-label">Default Tax Residency Pack</span>
                  <select
                    className="fp-input"
                    value={taxResidencyPack}
                    onChange={(e) =>
                      setTaxResidencyPack(e.target.value as 'US' | 'ES' | 'US_ES' | 'EU_GENERIC')
                    }
                  >
                    <option value="US_ES">US + Spain (US_ES)</option>
                    <option value="US">United States (US)</option>
                    <option value="ES">Spain (ES)</option>
                    <option value="EU_GENERIC">EU Generic (EU_GENERIC)</option>
                  </select>
                </label>

                <label className="fp-field">
                  <span className="fp-field-label">Default Sync Cadence (hours)</span>
                  <input
                    type="number"
                    className="fp-input"
                    min={1}
                    max={720}
                    step={1}
                    value={syncCadenceHours}
                    onChange={(e) => setSyncCadenceHours(e.target.value)}
                  />
                  <span className="fp-field-hint">
                    Default freshness window for new institutions and existing ones using the previous default (1–720h).
                  </span>
                </label>
              </div>

              <label className="fp-checkbox-row">
                <input
                  type="checkbox"
                  checked={ipPreflightEnabled}
                  onChange={(e) => setIpPreflightEnabled(e.target.checked)}
                />
                <span>
                  Enable IP-country pre-flight check before syncing country-restricted institutions (VPN safety)
                </span>
              </label>

              <div className="fp-settings-actions">
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  disabled={!canSave}
                >
                  {saving ? 'Saving…' : 'Save General Settings'}
                </button>
              </div>
            </form>
          )}

          {section === 'planning' && (
            <form className="fp-settings-form" noValidate onSubmit={handleSavePlanning} data-testid="settings-form-planning">
              <fieldset className="fp-settings-fieldset">
                <legend>Age &amp; Retirement Horizon</legend>
                <div className="fp-settings-grid">
                  <div className="fp-field">
                    <label htmlFor="fp-setting-birth-date" className="fp-field-label">
                      Birthday (optional)
                    </label>
                    <div className="fp-inline-input">
                      <input
                        id="fp-setting-birth-date"
                        type="date"
                        className="fp-input"
                        value={birthDate}
                        onChange={(e) => {
                          const nextDob = e.target.value;
                          setBirthDate(nextDob);
                          const computed = nextDob.trim() ? computeAgeFromBirthDate(nextDob) : null;
                          if (computed !== null) {
                            setCurrentAge(String(computed));
                          }
                        }}
                      />
                      {birthDate.trim() && (
                        <button
                          type="button"
                          className="fp-btn"
                          onClick={() => setBirthDate('')}
                          aria-label="Clear birthday"
                        >
                          Clear
                        </button>
                      )}
                    </div>
                    <span className="fp-field-hint">
                      When set, your age automatically updates each year on your birthday.
                    </span>
                  </div>

                  <label className="fp-field">
                    <span className="fp-field-label">Current Age</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={18}
                      max={100}
                      step={1}
                      value={birthDate.trim() && derivedBirthAge !== null ? String(derivedBirthAge) : currentAge}
                      readOnly={Boolean(birthDate.trim())}
                      disabled={Boolean(birthDate.trim())}
                      onChange={(e) => setCurrentAge(e.target.value)}
                    />
                    <span className="fp-field-hint">
                      {birthDate.trim()
                        ? derivedBirthAge !== null
                          ? `Auto-calculated (${derivedBirthAge}) from birthday.`
                          : 'Enter a valid past birthday to compute age.'
                        : 'Manual age fallback used when birthday is blank.'}
                    </span>
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Target Retirement Age</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={25}
                      max={100}
                      step={1}
                      value={retirementAge}
                      onChange={(e) => setRetirementAge(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Life Expectancy</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={50}
                      max={120}
                      step={1}
                      value={lifeExpectancy}
                      onChange={(e) => setLifeExpectancy(e.target.value)}
                    />
                  </label>
                </div>
              </fieldset>

              <fieldset className="fp-settings-fieldset">
                <legend>Retirement Spending &amp; Strategy</legend>
                <div className="fp-settings-grid">
                  <label className="fp-field">
                    <span className="fp-field-label">Annual Spend</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={0}
                      step={annualSpendCurrency === 'JPY' ? 10000 : 100}
                      value={annualSpend}
                      onChange={(e) => setAnnualSpend(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Spend Currency</span>
                    <select
                      className="fp-input"
                      value={annualSpendCurrency}
                      onChange={(e) => setAnnualSpendCurrency(e.target.value as CurrencyCode)}
                    >
                      {SUPPORTED_CURRENCIES.map((ccy) => (
                        <option key={ccy} value={ccy}>
                          {CURRENCY_META[ccy].label}
                        </option>
                      ))}
                    </select>
                  </label>

                  <div className="fp-field">
                    <label htmlFor={strategySelectId} className="fp-field-label">
                      Default Withdrawal Strategy
                    </label>
                    <select
                      id={strategySelectId}
                      className="fp-input"
                      aria-describedby={strategyHintId}
                      value={withdrawalStrategy}
                      onChange={(e) =>
                        setWithdrawalStrategy(e.target.value as 'fixed_real' | 'guardrails' | 'vpw')
                      }
                    >
                      <option value="guardrails">Guardrails (Dynamic)</option>
                      <option value="fixed_real">Fixed Real (4% style)</option>
                      <option value="vpw">Variable Percentage (VPW)</option>
                    </select>
                    <span id={strategyHintId} className="fp-field-hint">
                      {getWithdrawalStrategyGuide(withdrawalStrategy).shortSummary}
                    </span>
                  </div>
                </div>
              </fieldset>

              <fieldset className="fp-settings-fieldset">
                <legend>Market Return &amp; Inflation Assumptions (%)</legend>
                <div className="fp-settings-grid">
                  <label className="fp-field">
                    <span className="fp-field-label">Equity Real Return (%)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={-5}
                      max={20}
                      step={0.1}
                      value={equityReturnPct}
                      onChange={(e) => setEquityReturnPct(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Bond Real Return (%)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={-5}
                      max={15}
                      step={0.1}
                      value={bondReturnPct}
                      onChange={(e) => setBondReturnPct(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Equity Volatility (%)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={1}
                      max={60}
                      step={0.5}
                      value={equityVolPct}
                      onChange={(e) => setEquityVolPct(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Bond Volatility (%)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={0.5}
                      max={30}
                      step={0.5}
                      value={bondVolPct}
                      onChange={(e) => setBondVolPct(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">Inflation Rate (%)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={0}
                      max={15}
                      step={0.1}
                      value={inflationPct}
                      onChange={(e) => setInflationPct(e.target.value)}
                    />
                  </label>
                </div>
              </fieldset>

              <fieldset className="fp-settings-fieldset">
                <legend>Social Security &amp; EU Pension</legend>
                <div className="fp-settings-grid">
                  <label className="fp-field">
                    <span className="fp-field-label">US Social Security Claim Age</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={62}
                      max={75}
                      step={1}
                      value={ssAge}
                      onChange={(e) => setSsAge(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">US Social Security Annual (USD)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={0}
                      step={100}
                      value={ssAnnualUsd}
                      onChange={(e) => setSsAnnualUsd(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">EU Pension Claim Age</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={55}
                      max={75}
                      step={1}
                      value={euPensionAge}
                      onChange={(e) => setEuPensionAge(e.target.value)}
                    />
                  </label>

                  <label className="fp-field">
                    <span className="fp-field-label">EU Pension Annual (EUR)</span>
                    <input
                      type="number"
                      className="fp-input"
                      min={0}
                      step={100}
                      value={euPensionAnnualEur}
                      onChange={(e) => setEuPensionAnnualEur(e.target.value)}
                    />
                  </label>
                </div>
              </fieldset>

              <fieldset className="fp-settings-fieldset">
                <legend>Rental Property Projection Assumptions (%)</legend>
                <div className="fp-settings-grid">
                  <div className="fp-field">
                    <label htmlFor="fp-set-rental-vacancy" className="fp-field-label">
                      Rental Vacancy Rate (%)
                    </label>
                    <input
                      id="fp-set-rental-vacancy"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={50}
                      step={0.5}
                      aria-describedby="fp-set-rental-vacancy-hint"
                      value={rentalVacancyPct}
                      onChange={(e) => setRentalVacancyPct(e.target.value)}
                    />
                    <span id="fp-set-rental-vacancy-hint" className="fp-field-hint">
                      Long-run vacancy allowance (% of gross rent); replaces TTM vacancy in projections.
                    </span>
                  </div>

                  <div className="fp-field">
                    <label htmlFor="fp-set-rental-maint" className="fp-field-label">
                      Maintenance &amp; Repairs (% of Rent)
                    </label>
                    <input
                      id="fp-set-rental-maint"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={50}
                      step={0.5}
                      aria-describedby="fp-set-rental-maint-hint"
                      value={rentalMaintenancePct}
                      onChange={(e) => setRentalMaintenancePct(e.target.value)}
                    />
                    <span id="fp-set-rental-maint-hint" className="fp-field-hint">
                      Ongoing repairs &amp; turnover reserve (% of gross rent); replaces TTM repairs in projections.
                    </span>
                  </div>

                  <div className="fp-field">
                    <label htmlFor="fp-set-rental-capex" className="fp-field-label">
                      CapEx Reserve (% of Rent)
                    </label>
                    <input
                      id="fp-set-rental-capex"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={50}
                      step={0.5}
                      aria-describedby="fp-set-rental-capex-hint"
                      value={rentalCapexPct}
                      onChange={(e) => setRentalCapexPct(e.target.value)}
                    />
                    <span id="fp-set-rental-capex-hint" className="fp-field-hint">
                      Long-term capital reserve (roof, HVAC, appliances) as % of gross rent.
                    </span>
                  </div>

                  <div className="fp-field">
                    <label htmlFor="fp-set-rental-mgmt" className="fp-field-label">
                      Management Fee Fallback (%)
                    </label>
                    <input
                      id="fp-set-rental-mgmt"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={30}
                      step={0.5}
                      aria-describedby="fp-set-rental-mgmt-hint"
                      value={rentalMgmtFeePct}
                      onChange={(e) => setRentalMgmtFeePct(e.target.value)}
                    />
                    <span id="fp-set-rental-mgmt-hint" className="fp-field-hint">
                      % of collected rent (EGI); applied only to self-managed or target-based rentals with no observed PM fee.
                    </span>
                  </div>

                  <div className="fp-field">
                    <label htmlFor="fp-set-rental-growth" className="fp-field-label">
                      Real Rent Growth (% above Inflation)
                    </label>
                    <input
                      id="fp-set-rental-growth"
                      type="number"
                      className="fp-input"
                      min={-5}
                      max={10}
                      step={0.1}
                      aria-describedby="fp-set-rental-growth-hint"
                      value={rentalRealGrowthPct}
                      onChange={(e) => setRentalRealGrowthPct(e.target.value)}
                    />
                    <span id="fp-set-rental-growth-hint" className="fp-field-hint">
                      0% keeps gross rent flat in real (inflation-adjusted) dollars.
                    </span>
                  </div>
                </div>
              </fieldset>

              <fieldset className="fp-settings-fieldset">
                <legend>Retirement Tax Assumptions (%)</legend>
                <div className="fp-settings-grid">
                  <div className="fp-field">
                    <label htmlFor="fp-set-income-tax" className="fp-field-label">
                      Estimated Income Tax Rate (%)
                    </label>
                    <input
                      id="fp-set-income-tax"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={60}
                      step={0.5}
                      aria-describedby="fp-set-income-tax-hint"
                      value={incomeTaxPct}
                      onChange={(e) => setIncomeTaxPct(e.target.value)}
                    />
                    <span id="fp-set-income-tax-hint" className="fp-field-hint">
                      Applied to Traditional IRA/401(k) &amp; RMDs, EU private pensions, Govt pensions, and positive net rental income.
                    </span>
                  </div>

                  <div className="fp-field">
                    <label htmlFor="fp-set-cg-tax" className="fp-field-label">
                      Estimated Capital Gains Tax Rate (%)
                    </label>
                    <input
                      id="fp-set-cg-tax"
                      type="number"
                      className="fp-input"
                      min={0}
                      max={50}
                      step={0.5}
                      aria-describedby="fp-set-cg-tax-hint"
                      value={capGainsTaxPct}
                      onChange={(e) => setCapGainsTaxPct(e.target.value)}
                    />
                    <span id="fp-set-cg-tax-hint" className="fp-field-hint">
                      Applied to the realized gain portion of Taxable Brokerage and appreciated Other Investment withdrawals.
                    </span>
                  </div>
                </div>
              </fieldset>

              <div className="fp-settings-actions">
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  disabled={!canSave}
                >
                  {saving ? 'Saving…' : 'Save Planning Assumptions'}
                </button>
              </div>
            </form>
          )}

          {section === 'swap_pairs' && (
            <form className="fp-settings-form" noValidate onSubmit={handleSaveSwapPairs} data-testid="settings-form-swap-pairs">
              <p className="fp-muted fp-settings-desc">
                Non-substantially-identical ETF replacement pairs used for Tax-Loss Harvesting recommendations.
              </p>
              <div className="fp-settings-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Ticker</th>
                      <th>Replacement Tickers (comma-separated)</th>
                      <th style={{ width: 56 }}>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {swapRows.map((row) => (
                      <tr key={row.id}>
                        <td>
                          <input
                            type="text"
                            className="fp-input"
                            aria-label="Source ticker"
                            placeholder="VOO"
                            value={row.ticker}
                            onChange={(e) =>
                              setSwapRows((prev) =>
                                prev.map((r) => (r.id === row.id ? { ...r, ticker: e.target.value } : r)),
                              )
                            }
                          />
                        </td>
                        <td>
                          <input
                            type="text"
                            className="fp-input"
                            aria-label={`Replacements for ${row.ticker || 'ticker'}`}
                            placeholder="RSP, XLG"
                            value={row.replacements}
                            onChange={(e) =>
                              setSwapRows((prev) =>
                                prev.map((r) => (r.id === row.id ? { ...r, replacements: e.target.value } : r)),
                              )
                            }
                          />
                        </td>
                        <td>
                          <button
                            type="button"
                            className="fp-btn"
                            aria-label={`Remove ${row.ticker || 'row'}`}
                            onClick={() => setSwapRows((prev) => prev.filter((r) => r.id !== row.id))}
                          >
                            <Trash2 size={13} aria-hidden="true" />
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <div className="fp-settings-actions">
                <div className="fp-controls">
                  <button
                    type="button"
                    className="fp-btn"
                    onClick={() =>
                      setSwapRows((prev) => [
                        ...prev,
                        { id: nextRowIdRef.current++, ticker: '', replacements: '' },
                      ])
                    }
                  >
                    <Plus size={13} aria-hidden="true" /> Add Pair
                  </button>
                  <button
                    type="button"
                    className="fp-btn"
                    onClick={() =>
                      setSwapRows(
                        Object.entries(DEFAULT_SWAP_PAIRS).map(([ticker, repls]) => ({
                          id: nextRowIdRef.current++,
                          ticker,
                          replacements: repls.join(', '),
                        })),
                      )
                    }
                  >
                    <RotateCcw size={13} aria-hidden="true" /> Reset Defaults
                  </button>
                </div>
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  disabled={!canSave}
                >
                  {saving ? 'Saving…' : 'Save Swap Pairs'}
                </button>
              </div>
            </form>
          )}

          {section === 'country_groups' && (
            <form
              className="fp-settings-form"
              noValidate
              onSubmit={handleSaveCountryGroups}
              data-testid="settings-form-country-groups"
            >
              <p className="fp-muted fp-settings-desc">
                VPN country partitions used by the sync orchestrator to verify outbound IP country before syncing
                geo-restricted institutions.
              </p>
              <div className="fp-settings-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Code</th>
                      <th>Label</th>
                      <th>Expected IP ISO Codes</th>
                      <th style={{ width: 56 }}>Action</th>
                    </tr>
                  </thead>
                  <tbody>
                    {groupRows.map((row) => {
                      const isGlobal = row.lockedGlobal;
                      return (
                        <tr key={row.id}>
                          <td>
                            <input
                              type="text"
                              className="fp-input"
                              aria-label="Country group code"
                              placeholder="US"
                              value={row.code}
                              disabled={isGlobal}
                              onChange={(e) =>
                                setGroupRows((prev) =>
                                  prev.map((r) => (r.id === row.id ? { ...r, code: e.target.value } : r)),
                                )
                              }
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              className="fp-input"
                              aria-label={`Label for ${row.code || 'group'}`}
                              placeholder="United States"
                              value={row.label}
                              onChange={(e) =>
                                setGroupRows((prev) =>
                                  prev.map((r) => (r.id === row.id ? { ...r, label: e.target.value } : r)),
                                )
                              }
                            />
                          </td>
                          <td>
                            <input
                              type="text"
                              className="fp-input"
                              aria-label={`Expected IP countries for ${row.code || 'group'}`}
                              placeholder={isGlobal ? 'None (No VPN)' : 'US'}
                              value={isGlobal ? '' : row.expectedIps}
                              disabled={isGlobal}
                              onChange={(e) =>
                                setGroupRows((prev) =>
                                  prev.map((r) => (r.id === row.id ? { ...r, expectedIps: e.target.value } : r)),
                                )
                              }
                            />
                          </td>
                          <td>
                            <button
                              type="button"
                              className="fp-btn"
                              aria-label={`Remove ${row.code || 'group'}`}
                              disabled={isGlobal}
                              onClick={() => setGroupRows((prev) => prev.filter((r) => r.id !== row.id))}
                            >
                              <Trash2 size={13} aria-hidden="true" />
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <div className="fp-settings-actions">
                <button
                  type="button"
                  className="fp-btn"
                  onClick={() =>
                    setGroupRows((prev) => [
                      ...prev,
                      { id: nextRowIdRef.current++, code: '', label: '', expectedIps: '', lockedGlobal: false },
                    ])
                  }
                >
                  <Plus size={13} aria-hidden="true" /> Add Group
                </button>
                <button
                  type="submit"
                  className="fp-btn fp-btn--primary"
                  disabled={!canSave}
                >
                  {saving ? 'Saving…' : 'Save Country Groups'}
                </button>
              </div>
            </form>
          )}
        </div>

        <footer className="fp-settings-footer">
          <span className="fp-muted">Other profile settings:</span>
          <div className="fp-controls">
            <button
              type="button"
              className="fp-btn"
              onClick={() => {
                requestClose();
                onNavigateTab('allocation');
              }}
            >
              Allocation Targets
            </button>
            <button
              type="button"
              className="fp-btn"
              onClick={() => {
                requestClose();
                onNavigateTab('connections');
              }}
            >
              Google Drive Folders
            </button>
          </div>
        </footer>
      </div>
      )}
    </dialog>
  );
};
