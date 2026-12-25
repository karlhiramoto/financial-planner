import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { PluginUpdatesCard } from '../components/PluginUpdatesCard';
import type { PluginUpdateStatus } from '../types';
import { dashboardStateResult, makeBridge, makeConnections } from './fixtures';

function makeUpdateStatus(overrides: Partial<PluginUpdateStatus> = {}): PluginUpdateStatus {
  return {
    current_version: '0.1.0',
    running_version: '0.1.0',
    install_mode: 'release_managed',
    can_self_update: true,
    auto_check_updates: false,
    ui_bundle_present: true,
    last_checked_at: null,
    latest_version: null,
    latest_tag: null,
    update_available: false,
    release_url: null,
    release_notes: '',
    published_at: null,
    pending_restart_version: null,
    should_auto_check: false,
    ...overrides,
  };
}

describe('PluginUpdatesCard', () => {
  it('checks for updates manually, toggles release notes, and installs after inline two-step confirmation', async () => {
    const updatedMeta = makeUpdateStatus({
      last_checked_at: '2026-12-19T15:00:00Z',
      latest_version: '0.2.0',
      latest_tag: 'v0.2.0',
      update_available: true,
      release_url: 'https://github.com/karlhiramoto/financial-planner/releases/tag/v0.2.0',
      release_notes: '- Zero-build releases\n- Faster updates',
    });
    const postInstallMeta = makeUpdateStatus({
      current_version: '0.2.0',
      running_version: '0.1.0',
      last_checked_at: '2026-12-19T15:01:00Z',
      latest_version: '0.2.0',
      latest_tag: 'v0.2.0',
      update_available: false,
      pending_restart_version: '0.2.0',
    });

    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_check_plugin_updates') {
        return { status: 'ok', plugin_update: updatedMeta };
      }
      if (name === 'app_install_plugin_update') {
        return {
          status: 'updated',
          install_mode: 'release_managed',
          previous_version: '0.1.0',
          new_version: '0.2.0',
          ui_updated: true,
          restart_required: true,
          message: 'Updated to v0.2.0. Restart required.',
          plugin_update: postInstallMeta,
        };
      }
      return {};
    });

    const bridge = makeBridge({ callServerTool });
    const onUpdateStatusChange = vi.fn();
    render(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus()}
        bridge={bridge}
        dataMode="live"
        canCallServerTools={true}
        onUpdateStatusChange={onUpdateStatusChange}
      />,
    );

    expect(screen.getByTestId('plugin-version-badge')).toHaveTextContent('v0.1.0');
    expect(screen.getByTestId('plugin-install-mode-badge')).toHaveTextContent('Managed Release');

    fireEvent.click(screen.getByRole('button', { name: /Check for Updates/i }));
    await waitFor(() => {
      expect(screen.getByTestId('plugin-update-available-badge')).toHaveTextContent('v0.2.0');
    });
    expect(callServerTool).toHaveBeenCalledWith('app_check_plugin_updates', { force: true });

    // Show release notes & open link
    fireEvent.click(screen.getByRole('button', { name: /Show Release Notes/i }));
    expect(screen.getByTestId('plugin-release-notes')).toHaveTextContent('Zero-build releases');
    fireEvent.click(screen.getByRole('button', { name: /^Release Notes$/i }));
    expect(bridge.openLink).toHaveBeenCalledWith(
      'https://github.com/karlhiramoto/financial-planner/releases/tag/v0.2.0',
    );

    // Clicking Install opens inline confirmation (does not call server yet)
    fireEvent.click(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i }));
    expect(screen.getByTestId('confirm-plugin-update-panel')).toBeInTheDocument();
    expect(callServerTool).not.toHaveBeenCalledWith('app_install_plugin_update', expect.anything());

    // Escape closes confirmation cleanly
    fireEvent.keyDown(screen.getByTestId('confirm-plugin-update-panel'), { key: 'Escape' });
    expect(screen.queryByTestId('confirm-plugin-update-panel')).not.toBeInTheDocument();

    // Confirm install invokes app_install_plugin_update and shows restart banner
    fireEvent.click(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm Install v0\.2\.0/i }));
    await waitFor(() => {
      expect(screen.getByTestId('plugin-restart-banner')).toHaveTextContent('Updated to v0.2.0');
    });
    expect(callServerTool).toHaveBeenCalledWith('app_install_plugin_update', { target_version: '0.2.0' });
    expect(onUpdateStatusChange).toHaveBeenLastCalledWith(postInstallMeta);
  });

  it('persists opt-in 24h auto-check toggle in live mode and disables it in demo mode', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'saved', section: 'general' }));
    const bridge = makeBridge({ callServerTool });

    const { rerender } = render(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ auto_check_updates: false })}
        bridge={bridge}
        dataMode="live"
        canCallServerTools={true}
      />,
    );

    const checkbox = screen.getByRole('checkbox', { name: /Automatically check for updates every 24h/i });
    expect(checkbox).not.toBeChecked();
    expect(checkbox).not.toBeDisabled();

    fireEvent.click(checkbox);
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_save_profile_settings', {
        section: 'general',
        payload: { auto_check_updates: true },
      });
    });
    expect(checkbox).toBeChecked();

    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ auto_check_updates: true })}
        bridge={bridge}
        dataMode="demo"
        canCallServerTools={true}
      />,
    );
    expect(checkbox).toBeDisabled();
  });

  it('shows advisory copy and hides Install button for marketplace_readonly installs', () => {
    render(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({
          install_mode: 'marketplace_readonly',
          can_self_update: false,
          latest_version: '0.2.0',
          update_available: true,
        })}
        bridge={makeBridge()}
        dataMode="live"
        canCallServerTools={true}
      />,
    );

    expect(screen.getByTestId('plugin-install-mode-badge')).toHaveTextContent('Host Managed');
    expect(screen.getByTestId('marketplace-advisory-note')).toHaveTextContent(/Marketplace/i);
    expect(screen.getByTestId('marketplace-advisory-note')).toHaveTextContent(/Claude Desktop/i);
    expect(screen.queryByRole('button', { name: /Install Update/i })).not.toBeInTheDocument();
  });

  it('App fires one silent background update check when should_auto_check is true and suppresses offline errors', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_check_plugin_updates') {
        throw new Error('Offline network error');
      }
      return dashboardStateResult({ connections: makeConnections() }, { tab: 'connections' });
    });

    const bridge = makeBridge({ callServerTool });
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          data_mode: 'live',
          connections: makeConnections({
            plugin_update: makeUpdateStatus({
              auto_check_updates: true,
              should_auto_check: true,
            }),
          }),
        }}
      />,
    );

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_check_plugin_updates', { force: false });
    });
    // Silent offline fallback must NOT render a top-level error alert banner
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('App renders Connections tab update dot and clickable header update pill when update_available is true', async () => {
    const callServerTool = vi.fn(async () =>
      dashboardStateResult({ connections: makeConnections() }, { tab: 'connections' }),
    );
    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          data_mode: 'live',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            latest_version: '1.2.0',
            update_available: true,
          }),
        }}
      />,
    );

    expect(screen.getByTestId('header-version-badge')).toHaveTextContent('v1.0.0');
    expect(screen.getByTestId('header-version-badge')).toHaveAttribute(
      'title',
      'Financial Planner v1.0.0 (v1.2.0 available on GitHub)',
    );
    const updatePill = screen.getByTestId('header-update-badge');
    expect(updatePill).toHaveTextContent('Update available (v1.2.0)');
    expect(updatePill).toHaveAttribute('aria-label', 'Plugin update available (v1.2.0). Open Connections tab');
    expect(updatePill).toHaveAttribute('title', 'Plugin update available (v1.2.0) — click to open Connections');
    expect(screen.getByTestId('connections-update-dot')).toBeInTheDocument();
    // Tab accessible name stays unchanged
    expect(screen.getByRole('tab', { name: 'Connections' })).toBeInTheDocument();

    // Clicking the header update pill jumps to Connections
    fireEvent.click(updatePill);
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: 'Connections' })).toHaveAttribute('aria-selected', 'true');
    });
  });

  it('App runs background GitHub update check on Overview (Pull mode) and surfaces header pill', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_check_plugin_updates') {
        return {
          status: 'ok',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            latest_version: '1.3.0',
            update_available: true,
            auto_check_updates: true,
            should_auto_check: false,
            last_checked_at: '2026-12-19T12:00:00Z',
          }),
        };
      }
      return dashboardStateResult({ connections: makeConnections() }, { tab: 'connections' });
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          data_mode: 'live',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            auto_check_updates: true,
            should_auto_check: true,
          }),
        }}
      />,
    );

    expect(screen.queryByTestId('header-update-badge')).not.toBeInTheDocument();
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_check_plugin_updates', { force: false });
      expect(screen.getByTestId('header-update-badge')).toHaveTextContent('Update available (v1.3.0)');
    });
  });

  it('App renders Restart header pill when pending_restart_version is set and normalizes leading v / whitespace', () => {
    const { rerender } = render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'overview',
          data_mode: 'live',
          plugin_update: makeUpdateStatus({
            current_version: '1.2.0',
            running_version: '1.0.0',
            pending_restart_version: 'v1.2.0 (abc1234)',
          }),
        }}
      />,
    );

    expect(screen.getByTestId('header-version-badge')).toHaveTextContent('v1.0.0');
    expect(screen.getByTestId('header-update-badge')).toHaveTextContent('Restart for v1.2.0 (abc1234)');

    rerender(
      <App
        key="blank-pending"
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'overview',
          data_mode: 'live',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            pending_restart_version: '   ',
            update_available: false,
          }),
        }}
      />,
    );
    expect(screen.queryByTestId('header-update-badge')).not.toBeInTheDocument();

    rerender(
      <App
        key="blank-latest"
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'overview',
          data_mode: 'live',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            latest_version: '   ',
            update_available: true,
          }),
        }}
      />,
    );
    const fallbackPill = screen.getByTestId('header-update-badge');
    expect(fallbackPill.textContent).toBe('Update available');
    expect(fallbackPill).toHaveAttribute('aria-label', 'Plugin update available. Open Connections tab');
    expect(fallbackPill).toHaveAttribute('title', 'Plugin update available — click to open Connections');
  });

  it('App hides header update pill and skips background GitHub check in Demo Mode', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'ok' }));
    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          data_mode: 'demo',
          plugin_update: makeUpdateStatus({
            current_version: '1.0.0',
            running_version: '1.0.0',
            latest_version: '1.4.0',
            update_available: true,
            auto_check_updates: true,
            should_auto_check: true,
          }),
        }}
      />,
    );

    // Flush effects deterministically and assert positive settled UI signals before checking negative call guard.
    await act(async () => {
      await Promise.resolve();
    });
    expect(screen.getByTestId('header-version-badge')).toHaveTextContent('v1.0.0');
    expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    expect(screen.queryByTestId('header-update-badge')).not.toBeInTheDocument();
    expect(callServerTool).not.toHaveBeenCalledWith('app_check_plugin_updates', expect.anything());
  });

  it('surfaces assertive error alerts, locks controls in demo/syncPending/disconnected states, and drops late mode-switch responses', async () => {
    let resolveCheck!: (val: Record<string, unknown>) => void;
    const pendingCheck = new Promise<Record<string, unknown>>((r) => {
      resolveCheck = r;
    });
    const callServerTool = vi.fn((name: string): Promise<Record<string, unknown>> => {
      if (name === 'app_check_plugin_updates') return pendingCheck;
      return Promise.reject(new Error('Network down'));
    });
    const bridge = makeBridge({ callServerTool, canOpenLinks: false });

    const { rerender } = render(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({
          latest_version: '0.2.0',
          update_available: true,
          release_url: 'https://github.com/karlhiramoto/financial-planner/releases/tag/v0.2.0',
        })}
        bridge={bridge}
        dataMode="live"
        dataModeResetSeq={1}
        canCallServerTools={true}
        syncPending={false}
      />,
    );

    // canOpenLinks=false hides external Release Notes link button
    expect(screen.queryByRole('button', { name: /^Release Notes$/i })).not.toBeInTheDocument();

    // Toggle auto-check failure shows assertive role="alert" and does not flip checkbox
    const checkbox = screen.getByRole('checkbox', { name: /Automatically check for updates every 24h/i });
    fireEvent.click(checkbox);
    await waitFor(() => {
      const alert = screen.getByRole('alert');
      expect(alert).toHaveAttribute('aria-live', 'assertive');
      expect(alert).toHaveTextContent(/Network down/i);
    });
    expect(checkbox).not.toBeChecked();

    // Start an async update check, then switch data mode before it settles -> notice clears & late result is dropped
    fireEvent.click(screen.getByRole('button', { name: /Check for Updates/i }));
    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({
          latest_version: '0.2.0',
          update_available: true,
        })}
        bridge={bridge}
        dataMode="demo"
        dataModeResetSeq={2}
        canCallServerTools={true}
        syncPending={false}
      />,
    );
    expect(screen.queryByTestId('plugin-update-notice')).not.toBeInTheDocument();
    // Install button is disabled in Demo Mode
    expect(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i })).toBeDisabled();

    await act(async () => {
      resolveCheck({
        status: 'ok',
        plugin_update: makeUpdateStatus({ latest_version: '9.9.9', update_available: true }),
      });
      await Promise.resolve();
    });
    expect(screen.queryByText(/9\.9\.9/)).not.toBeInTheDocument();

    // syncPending=true disables Install in Live Mode
    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ latest_version: '0.2.0', update_available: true })}
        bridge={bridge}
        dataMode="live"
        dataModeResetSeq={3}
        canCallServerTools={true}
        syncPending={true}
      />,
    );
    expect(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i })).toBeDisabled();

    // canCallServerTools=false disables Check, Install, and Auto-Check toggle
    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ latest_version: '0.2.0', update_available: true })}
        bridge={bridge}
        dataMode="live"
        dataModeResetSeq={3}
        canCallServerTools={false}
        syncPending={false}
      />,
    );
    expect(screen.getByRole('button', { name: /Check for Updates/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i })).toBeDisabled();
    expect(screen.getByRole('checkbox', { name: /Automatically check for updates every 24h/i })).toBeDisabled();

    // Closing stale confirmation panel when pluginUpdate refreshes to up-to-date
    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ latest_version: '0.2.0', update_available: true })}
        bridge={bridge}
        dataMode="live"
        dataModeResetSeq={4}
        canCallServerTools={true}
        syncPending={false}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i }));
    expect(screen.getByTestId('confirm-plugin-update-panel')).toBeInTheDocument();
    rerender(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({ current_version: '0.2.0', latest_version: '0.2.0', update_available: false })}
        bridge={bridge}
        dataMode="live"
        dataModeResetSeq={4}
        canCallServerTools={true}
        syncPending={false}
      />,
    );
    expect(screen.queryByTestId('confirm-plugin-update-panel')).not.toBeInTheDocument();
  });

  it('toggling auto-check inside App updates parent state without React render-phase setState warnings', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_save_profile_settings') {
        return { status: 'saved' };
      }
      return dashboardStateResult({ connections: makeConnections() }, { tab: 'connections' });
    });

    try {
      render(
        <App
          testBridge={makeBridge({ callServerTool })}
          initialState={{
            active_tab: 'connections',
            data_mode: 'live',
            connections: makeConnections({
              plugin_update: makeUpdateStatus({
                auto_check_updates: false,
                should_auto_check: false,
              }),
            }),
          }}
        />,
      );

      const checkbox = screen.getByRole('checkbox', { name: /Automatically check for updates every 24h/i });
      expect(checkbox).not.toBeChecked();
      fireEvent.click(checkbox);

      await waitFor(() => {
        expect(checkbox).toBeChecked();
      });
      expect(callServerTool).toHaveBeenCalledWith('app_save_profile_settings', {
        section: 'general',
        payload: { auto_check_updates: true },
      });
      expect(errorSpy).not.toHaveBeenCalled();
    } finally {
      errorSpy.mockRestore();
    }
  });

  it('git_checkout install omits target_version when invoking app_install_plugin_update', async () => {
    const callServerTool = vi.fn(async () => ({
      status: 'updated',
      install_mode: 'git_checkout',
      previous_version: '0.1.0',
      new_version: '0.2.0',
      ui_updated: true,
      restart_required: true,
      message: 'Pulled v0.2.0',
      plugin_update: makeUpdateStatus({
        install_mode: 'git_checkout',
        current_version: '0.2.0',
        running_version: '0.1.0',
        latest_version: '0.2.0',
        update_available: false,
        pending_restart_version: '0.2.0',
      }),
    }));

    render(
      <PluginUpdatesCard
        pluginUpdate={makeUpdateStatus({
          install_mode: 'git_checkout',
          latest_version: '0.2.0',
          update_available: true,
        })}
        bridge={makeBridge({ callServerTool })}
        dataMode="live"
        canCallServerTools={true}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Install Update \(v0\.2\.0\)/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm Install v0\.2\.0/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_install_plugin_update', {});
    });
  });
});
