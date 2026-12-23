import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import axios from 'axios';
import InsightWidget from './InsightWidget';

vi.mock('axios');

describe('InsightWidget', () => {
    beforeEach(() => {
        vi.useFakeTimers();
        vi.clearAllMocks();
    });

    afterEach(() => {
        vi.useRealTimers();
    });

    it('clamps currentIndex cleanly when setInterval shrinks insights list', async () => {
        axios.get.mockResolvedValueOnce({
            data: [
                { id: 1, title: 'High Water Temp', message: 'Check cooling', severity: 'WARNING' },
                { id: 2, title: 'Nutrient Uptake', message: 'EC trending down', severity: 'INFO' },
                { id: 3, title: 'pH Drift', message: 'pH rising', severity: 'DANGER' },
            ],
        });

        await act(async () => {
            render(<InsightWidget />);
        });

        expect(screen.getByText('High Water Temp')).toBeInTheDocument();

        fireEvent.click(screen.getByText(/Next Insight/i));
        fireEvent.click(screen.getByText(/Next Insight/i));
        expect(screen.getByText('pH Drift')).toBeInTheDocument();
        expect(screen.getByText('3 / 3')).toBeInTheDocument();

        axios.get.mockResolvedValueOnce({
            data: [
                { id: 1, title: 'High Water Temp', message: 'Check cooling', severity: 'WARNING' },
            ],
        });

        await act(async () => {
            await vi.advanceTimersByTimeAsync(30000);
        });

        expect(screen.getByText('High Water Temp')).toBeInTheDocument();
    });

    it('renders 1-click EC trial action and deep-link to /pump?focus=ec for SUGGEST_EC_TRIAL', async () => {
        axios.get.mockResolvedValueOnce({
            data: [
                {
                    id: 42,
                    rule_key: 'HUNGRY_PLANTS',
                    title: 'Heavy Feeding Activity',
                    message: 'EC dropped quickly.',
                    severity: 'INFO',
                    action_type: 'SUGGEST_EC_TRIAL',
                    action_payload: {
                        delta_ec: 0.1,
                        suggested_min: 1.1,
                        suggested_max: 1.7,
                        trial_hours: 24,
                    },
                },
            ],
        });
        axios.post.mockResolvedValueOnce({
            data: { message: 'Applied 24h EC trial: 1.10–1.70 mS/cm.' },
        });

        await act(async () => {
            render(<InsightWidget />);
        });

        expect(screen.getByText(/Suggested: \+0\.1 EC/i)).toBeInTheDocument();
        expect(screen.getByText(/24h trial/i)).toBeInTheDocument();
        const adjustLink = screen.getByRole('link', { name: /Adjust EC Limits/i });
        expect(adjustLink).toHaveAttribute('href', '/pump?focus=ec');

        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: /Apply \+0\.1 EC Trial/i }));
        });

        expect(axios.post).toHaveBeenCalledWith('/api/insights/42/apply_action', { decision: 'apply' });
        expect(screen.getByText(/Applied 24h EC trial/i)).toBeInTheDocument();
    });

    it('renders Keep/Increase/Decrease buttons for EVALUATE_EC_TRIAL', async () => {
        axios.get.mockResolvedValueOnce({
            data: [
                {
                    id: 55,
                    rule_key: 'EC_TRIAL_COMPLETE',
                    title: 'EC Trial Complete: Keep EC',
                    message: 'Trial finished cleanly.',
                    severity: 'INFO',
                    action_type: 'EVALUATE_EC_TRIAL',
                    action_payload: {
                        trial_id: 7,
                        recommendation: 'keep',
                        delta_ec: 0.1,
                        suggested_min: 1.1,
                        suggested_max: 1.7,
                        trial_hours: 24,
                    },
                },
            ],
        });
        axios.post.mockResolvedValueOnce({
            data: { message: 'Applied 24h EC trial.' },
        });

        await act(async () => {
            render(<InsightWidget />);
        });

        expect(screen.getByRole('button', { name: 'Keep EC' })).toBeInTheDocument();
        expect(screen.getByRole('button', { name: 'Increase +0.1 EC' })).toBeInTheDocument();
        await act(async () => {
            fireEvent.click(screen.getByRole('button', { name: 'Decrease -0.1 EC' }));
        });

        expect(axios.post).toHaveBeenCalledWith('/api/insights/55/apply_action', { decision: 'decrease' });
    });

    it('toggles collapsible Data Proof panel showing reasoning and evidence, and resets on next insight', async () => {
        axios.get.mockResolvedValueOnce({
            data: [
                {
                    id: 71,
                    rule_key: 'HUNGRY_PLANTS',
                    title: 'Heavy Feeding Activity',
                    message: 'EC dropped steadily.',
                    severity: 'INFO',
                    action_type: 'SUGGEST_EC_TRIAL',
                    action_payload: {
                        delta_ec: 0.1,
                        suggested_min: 1.1,
                        suggested_max: 1.7,
                        trial_hours: 24,
                        reasoning: 'Zero pump runs in 90m and stable pH.',
                        evidence: {
                            ec_delta_1h: -0.22,
                            ph_delta_4h: 0.02,
                            recent_pump_runs_90m: 0,
                        },
                    },
                },
                {
                    id: 72,
                    rule_key: 'TANK_DEPLETION_4',
                    title: 'Low Tank Forecast: pH DOWN',
                    message: 'Refill soon.',
                    severity: 'WARNING',
                    action_type: 'GO_TO_TANKS',
                    action_payload: {
                        reasoning: 'Projected empty in ~1.2 day(s).',
                        evidence: {
                            daily_ml_used: 85.0,
                        },
                    },
                },
            ],
        });

        await act(async () => {
            render(<InsightWidget />);
        });

        // Collapsed by default
        expect(screen.queryByText(/Zero pump runs in 90m/i)).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Show Data Proof/i })).toBeInTheDocument();

        // Expand proof
        fireEvent.click(screen.getByRole('button', { name: /Show Data Proof/i }));
        expect(screen.getByText(/Zero pump runs in 90m and stable pH\./i)).toBeInTheDocument();
        expect(screen.getByText(/Ec Delta 1h: -0\.22/i)).toBeInTheDocument();
        expect(screen.getByText(/Ph Delta 4h: 0\.02/i)).toBeInTheDocument();
        expect(screen.getByText(/Recent Pump Runs 90m: 0/i)).toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Hide Data Proof/i })).toBeInTheDocument();

        // Switching to next insight collapses proof cleanly
        fireEvent.click(screen.getByRole('button', { name: /Next Insight/i }));
        expect(screen.getByText('Low Tank Forecast: pH DOWN')).toBeInTheDocument();
        expect(screen.queryByText(/Projected empty in/i)).not.toBeInTheDocument();
        expect(screen.getByRole('button', { name: /Show Data Proof/i })).toBeInTheDocument();
    });
});
