import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import Pump from './Pump';

const { mockOn, mockOff } = vi.hoisted(() => ({
 mockOn: vi.fn(),
 mockOff: vi.fn(),
}));

vi.mock('../socket', () => ({
 default: {
 on: mockOn,
 off: mockOff,
 },
}));

vi.mock('axios');

describe('Pump Component', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({ status: 200, data: { pump1: 'stopped', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' } });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({ status: 200, data: { 
 ph: { min: 5.5, max: 6.5, active: true }, 
 tds: { min: 1.0, max: 3.0, active: true },
 temperature: { min: 18, max: 24, active: true },
 humidity: { min: 40, max: 80, active: true }
 } });
 }
 return Promise.resolve({ status: 200, data: {} });
 });
 });

 it('renders correctly and fetches initial data', async () => {
 render(<Pump />);
 expect(screen.getByText('Pump Control System')).toBeInTheDocument();
 expect(screen.getByText('Pump Controls')).toBeInTheDocument();
 
 await waitFor(() => {
 expect(axios.get).toHaveBeenCalledWith('/pump/status');
 expect(axios.get).toHaveBeenCalledWith('/sensor/limits');
 });

 // Check EC label is mS/cm (not ppm)
 expect(screen.getByText('1 - 3 mS/cm')).toBeInTheDocument();
 expect(screen.queryByText(/ppm/i)).not.toBeInTheDocument();
 });

 it('triggers a pump start when clicked', async () => {
 axios.post.mockResolvedValue({ status: 200 });
 
 render(<Pump />);
 
 await waitFor(() => {
 expect(axios.get).toHaveBeenCalledWith('/pump/status');
 });

 const triggerBtn = screen.getAllByText('Start')[0];
 fireEvent.click(triggerBtn);

 await waitFor(() => {
 expect(axios.post).toHaveBeenCalledWith('/pump/1/start', { duration: 5 });
 });
 });

 it('updates target setpoints and saves them without passing SyntheticEvent', async () => {
 axios.post.mockResolvedValue({ status: 200 });
 render(<Pump />);
 
 await waitFor(() => {
 expect(screen.getByDisplayValue('6.5')).toBeInTheDocument();
 });

 const phMinInput = screen.getByDisplayValue('5.5');
 fireEvent.change(phMinInput, { target: { value: '5.8' } });
 
 const saveBtn = screen.getByText('Save Settings');
 fireEvent.click(saveBtn);

 await waitFor(() => {
 expect(axios.post).toHaveBeenCalledWith('/sensor/limits', expect.objectContaining({
 ph: expect.objectContaining({ min: 5.8, max: 6.5 })
 }));
 });
 });

 it('toggles system mode via handleToggleMode and disables Save Limits in auto mode', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({ status: 200, data: { pump1: 'stopped', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' } });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({
 status: 200,
 data: {
 active_plant: 'Lettuce',
 auto_mode: false,
 ph: { min: 5.5, max: 6.5, active: true },
 tds: { min: 1.0, max: 3.0, active: true },
 temperature: { min: 18, max: 24, active: true },
 humidity: { min: 40, max: 80, active: true },
 },
 });
 }
 return Promise.resolve({ status: 200, data: {} });
 });
 axios.post.mockResolvedValue({ status: 200, data: {} });

 render(<Pump />);

 await waitFor(() => {
 expect(screen.getByText('Autonomous')).toBeInTheDocument();
 });

 const saveLimitsBtn = screen.getByText('Save Limits');
 expect(saveLimitsBtn).not.toBeDisabled();

 fireEvent.click(screen.getByText('Autonomous'));

 await waitFor(() => {
 expect(axios.post).toHaveBeenCalledWith('/update_plant_status', { state: true });
 expect(saveLimitsBtn).toBeDisabled();
 });
 });

 it('saves EC limits onBlur with max="10"', async () => {
 axios.post.mockResolvedValue({ status: 200 });
 render(<Pump />);

 await waitFor(() => {
 expect(screen.getByDisplayValue('3')).toBeInTheDocument();
 });

 const ecMaxInput = screen.getByDisplayValue('3');
 expect(ecMaxInput).toHaveAttribute('max', '10');
 fireEvent.change(ecMaxInput, { target: { value: '3.5' } });
 fireEvent.blur(ecMaxInput);

 await waitFor(() => {
 expect(axios.post).toHaveBeenCalledWith('/sensor/limits', expect.objectContaining({
 tds: expect.objectContaining({ max: 3.5 }),
 }));
 });
 });

 it('separates fault_status, preserves it across pump_status_update, resets faults, and surfaces 409 error', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({
 status: 200,
 data: {
 pump1: 'stopped',
 pump2: 'stopped',
 pump3: 'stopped',
 pump4: 'stopped',
 fault_status: {
 '3': { key: 3, label: 'pH UP (Pump 3)', is_suspended: true, failures: 2, resume_time_str: '18:00 IST' },
 },
 },
 });
 }
 if (url === '/sensor/limits') {
 return Promise.resolve({
 status: 200,
 data: {
 ph: { min: 5.5, max: 6.5, active: true },
 tds: { min: 1.0, max: 3.0, active: true },
 temperature: { min: 18, max: 24, active: true },
 humidity: { min: 40, max: 80, active: true },
 },
 });
 }
 return Promise.resolve({ status: 200, data: {} });
 });

 const { unmount } = render(<Pump />);

 await waitFor(() => {
 expect(screen.getByText(/Hardware Fault Suspected/i)).toBeInTheDocument();
 expect(screen.getByText(/pH UP \(Pump 3\)/i)).toBeInTheDocument();
 });

 // Socket pump_status_update without fault_status must NOT wipe fault banner
 const pumpStatusHandler = mockOn.mock.calls.find(c => c[0] === 'pump_status_update')?.[1];
 act(() => {
 pumpStatusHandler({ pump1: 'running', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' });
 });

 expect(screen.getByText(/Hardware Fault Suspected/i)).toBeInTheDocument();

 // 1-tap reset button calls POST /api/dosing/reset_faults
 axios.post.mockResolvedValueOnce({ status: 200, data: { message: 'Reset' } });
 const resetBtn = screen.getByRole('button', { name: /Refilled & Fixed/i });
 await act(async () => {
 fireEvent.click(resetBtn);
 });
 expect(axios.post).toHaveBeenCalledWith('/api/dosing/reset_faults', {});

 // 409 error on pump start surfaces error banner
 axios.post.mockRejectedValueOnce({
 response: { status: 409, data: { error: 'Tank 1 is empty — refill before manual dosing' } },
 });
 const startBtn = screen.getAllByText('Start')[0];
 await act(async () => {
 fireEvent.click(startBtn);
 });
 expect(screen.getByText('Tank 1 is empty — refill before manual dosing')).toBeInTheDocument();

 // Scoped socket.off on unmount
 unmount();
 expect(mockOff).toHaveBeenCalledWith('grow_cycle_update', expect.any(Function));
 expect(mockOff).toHaveBeenCalledWith('limits_updated', expect.any(Function));
 expect(mockOff).toHaveBeenCalledWith('sensor_limits_updated', expect.any(Function));
 expect(mockOff).toHaveBeenCalledWith('pump_status_update', expect.any(Function));
 });
});
