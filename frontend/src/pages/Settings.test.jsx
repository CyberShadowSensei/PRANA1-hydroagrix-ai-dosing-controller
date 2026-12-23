import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import Settings from './Settings';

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

describe('Settings Page', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url.startsWith('/get_email_config')) {
 return Promise.resolve({
 data: { sender_email: 'bot@example.com', receiver_email: 'farmer@example.com' },
 });
 }
 if (url.startsWith('/api/dosing_config')) {
 return Promise.resolve({
 data: {
 reservoir_volume_l: 10.0,
 pump_flow_rate_ml_per_sec: 1.0,
 max_dose_time_sec: 60,
 min_dose_time_sec: 2.0,
 cooldown_minutes: 15,
 nutrient_gap_seconds: 10,
 dry_run_mode: false,
 nutrient_a_capacity_ml: 5000,
 nutrient_a_volume_ml: 3200,
 nutrient_b_capacity_ml: 5000,
 nutrient_b_volume_ml: 3100,
 ph_up_capacity_ml: 5000,
 ph_up_volume_ml: 4500,
 ph_down_capacity_ml: 5000,
 ph_down_volume_ml: 4100,
 },
 });
 }
 return Promise.resolve({ data: {} });
 });
 axios.post.mockResolvedValue({ status: 200, data: {} });
 });

 it('allows typing decimals cleanly in reservoir volume and flow rate without rounding/stripping, and omits unedited tank volumes on save', async () => {
 await act(async () => {
 render(<Settings />);
 });

 const reservoirInput = screen.getAllByDisplayValue('10')[0];
 fireEvent.change(reservoirInput, { target: { value: '12.5' } });
 expect(reservoirInput.value).toBe('12.5');

 // Switch flow rate unit to mL/s and type a decimal
 fireEvent.click(screen.getByRole('button', { name: 'mL/s' }));
 const flowInput = screen.getByPlaceholderText('e.g. 0.83');
 fireEvent.change(flowInput, { target: { value: '0.05' } });
 expect(flowInput.value).toBe('0.05');
 fireEvent.change(flowInput, { target: { value: '0.75' } });
 expect(flowInput.value).toBe('0.75');

 // Submit without editing any tank volume inputs
 const saveBtn = screen.getByRole('button', { name: /Save System & Dosing Specs/i });
 await act(async () => {
 fireEvent.click(saveBtn);
 });

 expect(axios.post).toHaveBeenCalledWith(
 '/api/dosing_config',
 expect.objectContaining({
 reservoir_volume_l: 12.5,
 pump_flow_rate_ml_per_sec: 0.75,
 })
 );

 const sentPayload = axios.post.mock.calls.find(c => c[0] === '/api/dosing_config')[1];
 expect(sentPayload).not.toHaveProperty('nutrient_a_volume_ml');
 expect(sentPayload).not.toHaveProperty('nutrient_b_volume_ml');
 expect(sentPayload).not.toHaveProperty('ph_up_volume_ml');
 expect(sentPayload).not.toHaveProperty('ph_down_volume_ml');
 });

 it('submits only explicitly edited tank volume field', async () => {
 await act(async () => {
 render(<Settings />);
 });

 const nutAInput = screen.getByDisplayValue('3200');
 fireEvent.change(nutAInput, { target: { value: '4800' } });

 const saveBtn = screen.getByRole('button', { name: /Save System & Dosing Specs/i });
 await act(async () => {
 fireEvent.click(saveBtn);
 });

 const sentPayload = axios.post.mock.calls.find(c => c[0] === '/api/dosing_config')[1];
 expect(sentPayload.nutrient_a_volume_ml).toBe(4800);
 expect(sentPayload).not.toHaveProperty('nutrient_b_volume_ml');
 expect(sentPayload).not.toHaveProperty('ph_up_volume_ml');
 expect(sentPayload).not.toHaveProperty('ph_down_volume_ml');
 });

 it('displays queued status message when triggering instant daily report email', async () => {
 await act(async () => {
 render(<Settings />);
 });

 const sendBtn = screen.getByRole('button', { name: /Send Instant Daily Report Email/i });
 await act(async () => {
 fireEvent.click(sendBtn);
 });

 expect(axios.post).toHaveBeenCalledWith('/send_report_email');
 expect(screen.getByText('Report email queued for delivery!')).toBeInTheDocument();
 });

 it('cleans up scoped socket listeners on unmount', async () => {
 let unmount;
 await act(async () => {
 ({ unmount } = render(<Settings />));
 });

 unmount();
 expect(mockOff).toHaveBeenCalledWith('tank_levels_updated', expect.any(Function));
 expect(mockOff).toHaveBeenCalledWith('pump_activity', expect.any(Function));
 });
});
