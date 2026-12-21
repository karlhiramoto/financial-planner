import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { SettingsDialog, computeAgeFromBirthDate } from '../components/SettingsDialog';
import { UserProfileConfig } from '../types';

const SAMPLE_PROFILE: UserProfileConfig = {
  base_currency: 'USD',
  secondary_currency: 'EUR',
  tax_residency_pack: 'US_ES',
  ip_preflight_enabled: true,
  default_sync_cadence_hours: 24,
  country_groups: {
    US: { label: 'United States', expected_ip_countries: ['US'] },
    ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
    GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
  },
  swap_pairs: {
    VOO: ['RSP', 'XLG'],
    QQQ: ['VGT', 'XLK'],
  },
  planning_assumptions: {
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
  },
};

describe('computeAgeFromBirthDate', () => {
  it('computes age accurately before and after birthday and on leap day', () => {
    expect(computeAgeFromBirthDate('1988-05-14', new Date(2026, 4, 13))).toBe(37);
    expect(computeAgeFromBirthDate('1988-05-14', new Date(2026, 4, 14))).toBe(38);
    expect(computeAgeFromBirthDate('1988-02-29', new Date(2026, 1, 28))).toBe(37);
    expect(computeAgeFromBirthDate('1988-02-29', new Date(2026, 2, 1))).toBe(38);
  });

  it('rejects invalid or future dates', () => {
    expect(computeAgeFromBirthDate('not-a-date')).toBeNull();
    expect(computeAgeFromBirthDate('2025-02-30')).toBeNull();
    expect(computeAgeFromBirthDate('2099-01-01', new Date(2026, 0, 1))).toBeNull();
  });
});

describe('SettingsDialog', () => {
  it('saves General & Sync settings including default_sync_cadence_hours', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    render(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );

    fireEvent.change(screen.getByLabelText(/Default Sync Cadence/i), { target: { value: '12' } });
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: /Save General Settings/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('general', {
        base_currency: 'USD',
        secondary_currency: 'EUR',
        tax_residency_pack: 'US_ES',
        ip_preflight_enabled: false,
        default_sync_cadence_hours: 12,
      });
    });
    expect(screen.getByTestId('settings-saved')).toHaveTextContent(/General & sync settings saved/i);
  });

  it('derives current_age from birthday, allows clearing birthday, and converts percent inputs on save', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    const dobYear = new Date().getFullYear() - 38;
    const dob = `${dobYear}-01-01`;

    render(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={SAMPLE_PROFILE}
        dataMode="demo"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );

    expect(screen.getByTestId('settings-demo-notice')).toBeInTheDocument();

    const dobInput = screen.getByLabelText(/^Birthday/i) as HTMLInputElement;
    const ageInput = screen.getByLabelText(/Current Age/i) as HTMLInputElement;
    expect(ageInput.disabled).toBe(false);

    fireEvent.change(dobInput, { target: { value: dob } });
    expect(ageInput.disabled).toBe(true);
    expect(ageInput.value).toBe('38');

    fireEvent.change(screen.getByLabelText(/Equity Real Return/i), { target: { value: '6.2' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith(
        'planning_assumptions',
        expect.objectContaining({
          birth_date: dob,
          current_age: 38,
          expected_equity_return_real: 0.062,
        }),
      );
    });

    // Clear birthday re-enables manual age editing
    fireEvent.click(screen.getByRole('button', { name: /Clear birthday/i }));
    expect(ageInput.disabled).toBe(false);

    // Default Withdrawal Strategy select shows live helper hint linked via aria-describedby without polluting its label
    const stratSelect = screen.getByLabelText(/^Default Withdrawal Strategy$/i) as HTMLSelectElement;
    const hintId = stratSelect.getAttribute('aria-describedby');
    expect(hintId).toBeTruthy();
    expect(document.getElementById(hintId!)).toHaveTextContent(/withdrawal rate drifts ±20%/i);
    fireEvent.change(stratSelect, { target: { value: 'vpw' } });
    expect(document.getElementById(hintId!)).toHaveTextContent(/rising percentage of your remaining portfolio/i);
  });

  it('validates and saves swap_pairs and country_groups and navigates to other tabs', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    const onNav = vi.fn();
    render(
      <SettingsDialog
        open={true}
        initialSection="swap_pairs"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={onNav}
      />,
    );

    // Rejects self-swap
    const vooRepls = screen.getByLabelText(/Replacements for VOO/i);
    fireEvent.change(vooRepls, { target: { value: 'VOO' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Swap Pairs/i }));
    expect(screen.getByTestId('settings-error')).toHaveTextContent(/cannot list itself/i);
    expect(onSave).not.toHaveBeenCalled();

    // Valid swap save
    fireEvent.change(vooRepls, { target: { value: 'IVV, SPLG' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Swap Pairs/i }));
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('swap_pairs', {
        pairs: { VOO: ['IVV', 'SPLG'], QQQ: ['VGT', 'XLK'] },
      });
    });

    // Switch to VPN Country Groups
    fireEvent.click(screen.getByRole('tab', { name: /VPN Country Groups/i }));
    expect(screen.getByRole('button', { name: /Remove GLOBAL/i })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /Save Country Groups/i }));
    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith('country_groups', {
        groups: SAMPLE_PROFILE.country_groups,
      });
    });

    // Footer link navigates to Allocation tab
    fireEvent.click(screen.getByRole('button', { name: /Allocation Targets/i }));
    expect(onNav).toHaveBeenCalledWith('allocation');
  });

  it('stays on active section with saved banner when profile prop updates after save, keeps newly typed GLOBAL removable, and handles dropped/rejected saves and keyboard tab nav', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    const { rerender } = render(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );

    // Keyboard ArrowRight switches from General to Planning & Retirement
    const generalTab = screen.getByRole('tab', { name: /General & Sync/i });
    fireEvent.keyDown(generalTab, { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: /Planning & Retirement/i })).toHaveAttribute('aria-selected', 'true');

    // Submit non-step decimal (5.55%) — allowed via noValidate
    fireEvent.change(screen.getByLabelText(/Equity Real Return/i), { target: { value: '5.55' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith(
        'planning_assumptions',
        expect.objectContaining({ expected_equity_return_real: 0.0555 }),
      );
    });

    // Simulate parent updating profile prop after save — must NOT bounce back to General or wipe saved banner
    const updatedProfile: UserProfileConfig = {
      ...SAMPLE_PROFILE,
      planning_assumptions: {
        ...SAMPLE_PROFILE.planning_assumptions,
        expected_equity_return_real: 0.0555,
      },
    };
    rerender(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={updatedProfile}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );
    expect(screen.getByRole('tab', { name: /Planning & Retirement/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('settings-saved')).toHaveTextContent(/Planning & retirement assumptions saved/i);

    // Typing GLOBAL in a newly added Country Group row keeps its Remove button enabled
    fireEvent.click(screen.getByRole('tab', { name: /VPN Country Groups/i }));
    fireEvent.click(screen.getByRole('button', { name: /Add Group/i }));
    const codeInputs = screen.getAllByLabelText(/Country group code/i) as HTMLInputElement[];
    fireEvent.change(codeInputs[codeInputs.length - 1], { target: { value: 'GLOBAL' } });
    const removeButtons = screen.getAllByRole('button', { name: /Remove GLOBAL/i });
    expect(removeButtons).toHaveLength(2);
    expect(removeButtons[0]).toBeDisabled();
    expect(removeButtons[1]).not.toBeDisabled();

    // Dropped save (returns false) does not show savedMsg
    const droppedSave = vi.fn().mockResolvedValue(false);
    rerender(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={updatedProfile}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={droppedSave}
        onNavigateTab={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole('tab', { name: /General & Sync/i }));
    fireEvent.click(screen.getByRole('button', { name: /Save General Settings/i }));
    await waitFor(() => expect(droppedSave).toHaveBeenCalled());
    expect(screen.queryByTestId('settings-saved')).not.toBeInTheDocument();

    // Rejected save surfaces settings-error
    const failingSave = vi.fn().mockRejectedValue(new Error('Disk full'));
    rerender(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={updatedProfile}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={failingSave}
        onNavigateTab={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Save General Settings/i }));
    await waitFor(() => {
      expect(screen.getByTestId('settings-error')).toHaveTextContent(/Disk full/i);
    });

    // canEdit=false disables submit button
    rerender(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={updatedProfile}
        dataMode="live"
        canEdit={false}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );
    expect(screen.getByRole('button', { name: /Save General Settings/i })).toBeDisabled();
  });

  it('disables Save and warns when profile is null, and bubbles mid-flight save errors after switching sections', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    const onSaveError = vi.fn();
    const { rerender } = render(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={null}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onSaveError={onSaveError}
        onNavigateTab={vi.fn()}
      />,
    );

    expect(screen.getByTestId('settings-profile-unloaded')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Save Planning Assumptions/i })).toBeDisabled();

    // Hydrate profile and trigger an in-flight save that rejects after user switches tabs
    let rejectSave!: (err: Error) => void;
    const pendingSave = vi.fn(
      () =>
        new Promise<boolean>((_resolve, reject) => {
          rejectSave = reject;
        }),
    );
    rerender(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={pendingSave}
        onSaveError={onSaveError}
        onNavigateTab={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));
    expect(pendingSave).toHaveBeenCalledTimes(1);

    // Switch to VPN tab while Planning save is still in flight — Save button stays disabled
    fireEvent.click(screen.getByRole('tab', { name: /VPN Country Groups/i }));
    expect(screen.getByRole('button', { name: /Saving/i })).toBeDisabled();

    // Reject the in-flight save — error must bubble via onSaveError instead of being silently lost
    rejectSave(new Error('retirement_age must be >= current_age'));
    await waitFor(() => {
      expect(onSaveError).toHaveBeenCalledWith(
        expect.stringContaining('retirement_age must be >= current_age'),
      );
    });
    expect(screen.getByRole('button', { name: /Save Country Groups/i })).not.toBeDisabled();
  });

  it('offers all 5 currencies in General settings and saves unified annual_spend + annual_spend_currency in Planning', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    render(
      <SettingsDialog
        open={true}
        initialSection="general"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );

    const baseSelect = screen.getByLabelText(/Default Base Currency/i) as HTMLSelectElement;
    const secondarySelect = screen.getByLabelText(/Secondary Currency/i) as HTMLSelectElement;
    expect(Array.from(baseSelect.options).map((o) => o.value)).toEqual(['USD', 'EUR', 'GBP', 'CHF', 'JPY']);
    expect(Array.from(secondarySelect.options).map((o) => o.value)).toEqual(['USD', 'EUR', 'GBP', 'CHF', 'JPY']);

    fireEvent.change(baseSelect, { target: { value: 'JPY' } });
    fireEvent.change(secondarySelect, { target: { value: 'CHF' } });
    fireEvent.click(screen.getByRole('button', { name: /Save General Settings/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith(
        'general',
        expect.objectContaining({
          base_currency: 'JPY',
          secondary_currency: 'CHF',
        }),
      );
    });

    fireEvent.click(screen.getByRole('tab', { name: /Planning & Retirement/i }));
    const spendInput = screen.getByLabelText(/^Annual Spend$/i);
    const spendCcySelect = screen.getByLabelText(/Spend Currency/i) as HTMLSelectElement;
    expect(Array.from(spendCcySelect.options).map((o) => o.value)).toEqual(['USD', 'EUR', 'GBP', 'CHF', 'JPY']);

    fireEvent.change(spendInput, { target: { value: '12000000' } });
    fireEvent.change(spendCcySelect, { target: { value: 'JPY' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith(
        'planning_assumptions',
        expect.objectContaining({
          annual_spend: 12000000,
          annual_spend_currency: 'JPY',
        }),
      );
    });
  });

  it('hydrates, validates, and saves rental property projection and retirement tax assumptions', async () => {
    const onSave = vi.fn().mockResolvedValue(true);
    const profileWithCustomRates: UserProfileConfig = {
      ...SAMPLE_PROFILE,
      planning_assumptions: {
        ...SAMPLE_PROFILE.planning_assumptions,
        rental_vacancy_rate: 0.06,
        rental_maintenance_pct: 0.09,
        rental_capex_pct: 0.04,
        rental_management_fee_pct: 0.08,
        rental_real_growth_rate: 0.01,
        effective_income_tax_rate: 0.24,
        capital_gains_tax_rate: 0.16,
      },
    };
    render(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={profileWithCustomRates}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={onSave}
        onNavigateTab={vi.fn()}
      />,
    );

    const vacInput = screen.getByLabelText(/Rental Vacancy Rate/i) as HTMLInputElement;
    const maintInput = screen.getByLabelText(/Maintenance & Repairs/i) as HTMLInputElement;
    const capexInput = screen.getByLabelText(/CapEx Reserve/i) as HTMLInputElement;
    const mgmtInput = screen.getByLabelText(/Management Fee Fallback/i) as HTMLInputElement;
    const growthInput = screen.getByLabelText(/Real Rent Growth/i) as HTMLInputElement;
    const incTaxInput = screen.getByLabelText(/Estimated Income Tax Rate/i) as HTMLInputElement;
    const cgTaxInput = screen.getByLabelText(/Estimated Capital Gains Tax Rate/i) as HTMLInputElement;

    // Verify hydrated percentages
    expect(vacInput.value).toBe('6');
    expect(maintInput.value).toBe('9');
    expect(capexInput.value).toBe('4');
    expect(mgmtInput.value).toBe('8');
    expect(growthInput.value).toBe('1');
    expect(incTaxInput.value).toBe('24');
    expect(cgTaxInput.value).toBe('16');

    // Verify hints are wired via aria-describedby (not concatenated into label accessible names)
    expect(vacInput.getAttribute('aria-describedby')).toBe('fp-set-rental-vacancy-hint');
    expect(document.getElementById('fp-set-rental-vacancy-hint')).toHaveTextContent(/replaces TTM vacancy/i);

    // Out-of-range checks across all 7 new fields
    const badRangeCases: Array<{ input: HTMLInputElement; badVal: string; errRe: RegExp; restoreVal: string }> = [
      { input: vacInput, badVal: '55', errRe: /Rental vacancy rate must be between 0% and 50%/i, restoreVal: '7.5' },
      { input: maintInput, badVal: '-1', errRe: /Rental maintenance & repairs reserve must be between 0% and 50%/i, restoreVal: '10' },
      { input: capexInput, badVal: '51', errRe: /Rental CapEx reserve must be between 0% and 50%/i, restoreVal: '6.5' },
      { input: mgmtInput, badVal: '35', errRe: /Rental management fee fallback must be between 0% and 30%/i, restoreVal: '9' },
      { input: growthInput, badVal: '-6', errRe: /Rental real rent growth must be between -5% and 10%/i, restoreVal: '-0' },
      { input: incTaxInput, badVal: '70', errRe: /Estimated income tax rate must be between 0% and 60%/i, restoreVal: '28' },
      { input: cgTaxInput, badVal: '', errRe: /Estimated capital gains tax rate must be between 0% and 50%/i, restoreVal: '18.5' },
    ];
    for (const c of badRangeCases) {
      fireEvent.change(c.input, { target: { value: c.badVal } });
      fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));
      expect(screen.getByTestId('settings-error')).toHaveTextContent(c.errRe);
      expect(onSave).not.toHaveBeenCalled();
      fireEvent.change(c.input, { target: { value: c.restoreVal } });
    }

    // Valid edits serialize cleanly as decimals (with -0 clamped to +0)
    fireEvent.click(screen.getByRole('button', { name: /Save Planning Assumptions/i }));

    await waitFor(() => {
      expect(onSave).toHaveBeenCalledWith(
        'planning_assumptions',
        expect.objectContaining({
          rental_vacancy_rate: 0.075,
          rental_maintenance_pct: 0.1,
          rental_capex_pct: 0.065,
          rental_management_fee_pct: 0.09,
          rental_real_growth_rate: 0,
          effective_income_tax_rate: 0.28,
          capital_gains_tax_rate: 0.185,
        }),
      );
    });
    const savedPayload = onSave.mock.calls[0][1] as Record<string, number>;
    expect(Object.is(savedPayload.rental_real_growth_rate, -0)).toBe(false);
  });

  it('hydrates legacy profiles omitting rental/tax keys with defaults and avoids IEEE-754 float display drift', () => {
    const { rerender } = render(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={SAMPLE_PROFILE}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={vi.fn().mockResolvedValue(true)}
        onNavigateTab={vi.fn()}
      />,
    );
    expect((screen.getByLabelText(/Rental Vacancy Rate/i) as HTMLInputElement).value).toBe('5');
    expect((screen.getByLabelText(/Maintenance & Repairs/i) as HTMLInputElement).value).toBe('8');
    expect((screen.getByLabelText(/CapEx Reserve/i) as HTMLInputElement).value).toBe('5');
    expect((screen.getByLabelText(/Management Fee Fallback/i) as HTMLInputElement).value).toBe('0');
    expect((screen.getByLabelText(/Real Rent Growth/i) as HTMLInputElement).value).toBe('0');
    expect((screen.getByLabelText(/Estimated Income Tax Rate/i) as HTMLInputElement).value).toBe('22');
    expect((screen.getByLabelText(/Estimated Capital Gains Tax Rate/i) as HTMLInputElement).value).toBe('15');

    // IEEE-754 tricky values (0.07 * 100 === 7.000000000000001, 0.14 * 100 === 14.000000000000002)
    rerender(
      <SettingsDialog
        open={false}
        initialSection="planning"
        profile={{
          ...SAMPLE_PROFILE,
          planning_assumptions: {
            ...SAMPLE_PROFILE.planning_assumptions,
            rental_vacancy_rate: 0.07,
            capital_gains_tax_rate: 0.14,
          },
        }}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={vi.fn().mockResolvedValue(true)}
        onNavigateTab={vi.fn()}
      />,
    );
    rerender(
      <SettingsDialog
        open={true}
        initialSection="planning"
        profile={{
          ...SAMPLE_PROFILE,
          planning_assumptions: {
            ...SAMPLE_PROFILE.planning_assumptions,
            rental_vacancy_rate: 0.07,
            capital_gains_tax_rate: 0.14,
          },
        }}
        dataMode="live"
        canEdit={true}
        onClose={vi.fn()}
        onSaveSection={vi.fn().mockResolvedValue(true)}
        onNavigateTab={vi.fn()}
      />,
    );
    expect((screen.getByLabelText(/Rental Vacancy Rate/i) as HTMLInputElement).value).toBe('7');
    expect((screen.getByLabelText(/Estimated Capital Gains Tax Rate/i) as HTMLInputElement).value).toBe('14');
  });
});
