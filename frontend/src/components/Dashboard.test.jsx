import { render, screen, act, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import Dashboard from './Dashboard';

const { mockOn, mockOff, mockDisconnect } = vi.hoisted(() => {
 return {
 mockOn: vi.fn(),
 mockOff: vi.fn(),
 mockDisconnect: vi.fn(),
 };
});

vi.mock('socket.io-client', () => {
 return {
 io: () => ({
 on: mockOn,
 off: mockOff,
 disconnect: mockDisconnect
 })
 };
});

vi.mock('axios', () => ({
 default: {
 defaults: { baseURL: '' },
 get: vi.fn(),
 post: vi.fn(),
 isCancel: vi.fn(() => false),
 },
}));

// Mock child components to prevent recharts and syncfusion issues in JSDOM
vi.mock('../components/ui/MoistureGauge', () => ({ default: () => <div data-testid="moisture-gauge" /> }));
vi.mock('../components/ui/TemperatureGauge', () => ({ default: () => <div data-testid="temp-gauge" /> }));
vi.mock('../components/ui/HumidityGauge', () => ({ default: () => <div data-testid="humidity-gauge" /> }));
vi.mock('../components/ui/TDSGauge', () => ({ default: () => <div data-testid="tds-gauge" /> }));
vi.mock('../components/ui/gauge', () => ({ default: () => <div data-testid="generic-gauge" /> }));
vi.mock('./QuickCameraWidget', () => ({ default: () => <div data-testid="quick-camera" /> }));
vi.mock('./QuickPumpWidget', () => ({ default: () => <div data-testid="quick-pump" /> }));
// Mock recharts
vi.mock('recharts', async () => {
 const actual = await vi.importActual('recharts');
 return {
 ...actual,
 ResponsiveContainer: ({ children }) => <div>{children}</div>,
 LineChart: () => <div data-testid="line-chart" />
 };
});

describe('Dashboard', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url === '/get_temperature_humidity_history') {
 return Promise.resolve({ data: { temperature_humidity_data: [] } });
 }
 if (url === '/get_ph_history') {
 return Promise.resolve({ data: { ph_data: [] } });
 }
 if (url === '/get_tds_history') {
 return Promise.resolve({ data: { tds_data: [] } });
 }
 if (url === '/get_grow_cycle_status') {
 return Promise.resolve({ data: { active: false, is_automatic: false } });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({ data: {} });
 }
 if (url.startsWith('/get_tank_levels')) {
 return Promise.resolve({ data: { tanks: [] } });
 }
 return Promise.resolve({ data: [] });
 });
 axios.post.mockResolvedValue({ status: 200, data: {} });
 });

 it('renders all gauges and widgets correctly', async () => {
 await act(async () => {
 render(<Dashboard />);
 });
 expect(screen.getByText('Sensor Dashboard')).toBeInTheDocument();

 expect(screen.getByTestId('temp-gauge')).toBeInTheDocument();
 expect(screen.getByTestId('humidity-gauge')).toBeInTheDocument();
 expect(screen.getByTestId('tds-gauge')).toBeInTheDocument();
 });

 it('updates state when telemetry is received via socket and keeps GrowCycleBanner listener stable', async () => {
 await act(async () => {
 render(<Dashboard />);
 });

 const offCountBefore = mockOff.mock.calls.filter(c => c[0] === 'grow_cycle_update').length;
 expect(offCountBefore).toBe(0);

 const telemetryCallback = mockOn.mock.calls.find(c => c[0] === 'telemetry_update')[1];
 act(() => {
 telemetryCallback({
 ph: 6.5,
 ec: 1.5,
 temperature: 24.1,
 humidity: 60.0,
 water_level: 80.0
 });
 });

 // Stabilized fetchGrowCycleStatus must prevent GrowCycleBanner from tearing down/rebinding listeners
 const offCountAfter = mockOff.mock.calls.filter(c => c[0] === 'grow_cycle_update').length;
 expect(offCountAfter).toBe(0);
 expect(screen.getByText('Sensor Dashboard')).toBeInTheDocument();
 });

 it('displays context-aware alert when pH is low in Manual mode without claiming automated correction is BLOCKED', async () => {
 axios.get.mockImplementation((url) => {
 if (url.startsWith('/get_tank_levels')) {
 return Promise.resolve({
 data: {
 tanks: [
 { tank_id: 1, current_volume_ml: 1000 },
 { tank_id: 2, current_volume_ml: 1000 },
 { tank_id: 3, current_volume_ml: 0 },
 { tank_id: 4, current_volume_ml: 1000 },
 ],
 },
 });
 }
 if (url === '/get_grow_cycle_status') {
 return Promise.resolve({ data: { active: true, is_automatic: false } });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({
 data: {
 ph: { min: 5.5, max: 6.5, active: true },
 tds: { min: 1.2, max: 2.0, active: true },
 },
 });
 }
 return Promise.resolve({ data: { temperature_humidity_data: [], ph_data: [], tds_data: [] } });
 });

 await act(async () => {
 render(<Dashboard />);
 });

 const telemetryCallback = mockOn.mock.calls.find(c => c[0] === 'telemetry_update')[1];
 act(() => {
 telemetryCallback({
 ph: 5.0,
 ec: 1.5,
 temperature: 24.0,
 humidity: 60.0
 });
 });

 expect(screen.getByText('System Alerts')).toBeInTheDocument();
 expect(screen.getByText(/Solution Tank 3 \(pH UP\) is empty/i)).toBeInTheDocument();
 expect(screen.queryByText(/automated correction is BLOCKED/i)).not.toBeInTheDocument();
 });

 it('prioritizes Autonomous cycleStatus.limits over manual sensorLimits even after limits_updated socket event', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/get_grow_cycle_status') {
 return Promise.resolve({
 data: {
 active: true,
 is_automatic: true,
 phase: 'Vegetative',
 limits: {
 ph: { min: 6.2, max: 6.8 },
 ec: { min: 1.8, max: 2.4 },
 },
 },
 });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({
 data: {
 ph: { min: 5.0, max: 7.5, active: true },
 tds: { min: 0.5, max: 3.0, active: true },
 },
 });
 }
 if (url.startsWith('/get_tank_levels')) {
 return Promise.resolve({
 data: {
 tanks: [
 { tank_id: 1, current_volume_ml: 1000 },
 { tank_id: 2, current_volume_ml: 1000 },
 { tank_id: 3, current_volume_ml: 1000 },
 { tank_id: 4, current_volume_ml: 1000 },
 ],
 },
 });
 }
 return Promise.resolve({ data: { temperature_humidity_data: [], ph_data: [], tds_data: [] } });
 });

 await act(async () => {
 render(<Dashboard />);
 });

 // Emit limits_updated from manual DB limits — should NOT override Autonomous phase limits
 const limitsCallback = mockOn.mock.calls.find(c => c[0] === 'limits_updated')[1];
 act(() => {
 limitsCallback({
 ph: { min: 5.0, max: 7.5, active: true },
 tds: { min: 0.5, max: 3.0, active: true },
 });
 });

 const telemetryCallback = mockOn.mock.calls.find(c => c[0] === 'telemetry_update')[1];
 act(() => {
 telemetryCallback({
 ph: 5.8, // within 5.0-7.5 manual, but BELOW 6.2 Autonomous phase min!
 ec: 2.0,
 temperature: 24.0,
 humidity: 60.0,
 });
 });

 expect(screen.getByText(/correcting toward Vegetative phase target/i)).toBeInTheDocument();

 // Also verify grow_cycle_update re-fetches /sensor/limits
 const initialLimitCalls = axios.get.mock.calls.filter(c => c[0] === '/sensor/limits').length;
 const cycleCallbacks = mockOn.mock.calls.filter(c => c[0] === 'grow_cycle_update').map(c => c[1]);
 expect(cycleCallbacks.length).toBeGreaterThanOrEqual(2);
 await act(async () => {
 cycleCallbacks.forEach(cb => cb({ active: true, is_automatic: true }));
 });
 expect(axios.get.mock.calls.filter(c => c[0] === '/sensor/limits').length).toBeGreaterThan(initialLimitCalls);
 });

 it('renders settling badge using data.is_stable_plateau and preserves effective_ec=0 during drain', async () => {
 await act(async () => {
 render(<Dashboard />);
 });

 const telemetryCallback = mockOn.mock.calls.find(c => c[0] === 'telemetry_update')[1];

 // Not draining, but plateau still settling -> circulation-settle-badge should show
 act(() => {
 telemetryCallback({
 ph: 6.2,
 ec: 1.5,
 is_drain_cycle: false,
 is_stable_plateau: false,
 temperature: 24.0,
 humidity: 60.0,
 });
 });
 expect(screen.getByTestId('circulation-settle-badge')).toBeInTheDocument();

 // Draining with effective_ec: 0 -> should hold 0 mS/cm (not truthy fallback to raw ec 0.4)
 act(() => {
 telemetryCallback({
 ph: 6.2,
 ec: 0.4,
 effective_ec: 0,
 is_drain_cycle: true,
 is_stable_plateau: false,
 pattern_status: 'CONFIRMED_PERIODIC',
 temperature: 24.0,
 humidity: 60.0,
 });
 });
 expect(screen.getByTestId('circulation-drain-badge')).toHaveTextContent('0 mS/cm');
 expect(screen.queryByText(/Add nutrient solution manually/i)).not.toBeInTheDocument();
 });
});
