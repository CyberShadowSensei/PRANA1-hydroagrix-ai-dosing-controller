import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import QuickPumpWidget from './QuickPumpWidget';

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

describe('QuickPumpWidget', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({
 data: { pump1: 'stopped', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' },
 });
 }
 if (url === '/api/dosing_config') {
 return Promise.resolve({ data: { pump_flow_rate_ml_per_sec: 1.0 } });
 }
 return Promise.resolve({ data: {} });
 });
 });

 it('renders correctly and fetches initial status', async () => {
 render(<QuickPumpWidget />);
 expect(screen.getByText('Manual Dosing')).toBeInTheDocument();
 
 await waitFor(() => {
 expect(axios.get).toHaveBeenCalledWith('/pump/status');
 expect(axios.get).toHaveBeenCalledWith('/api/dosing_config');
 });
 
 expect(screen.getByText('Nutrient A')).toBeInTheDocument();
 expect(screen.getByText('pH Down')).toBeInTheDocument();
 });

 it('triggers a pump start when clicked', async () => {
 axios.post.mockResolvedValue({ status: 200 });
 
 render(<QuickPumpWidget />);
 
 await waitFor(() => {
 expect(axios.get).toHaveBeenCalledWith('/pump/status');
 });

 const pump1Btn = screen.getByText('Nutrient A').closest('button');
 fireEvent.click(pump1Btn);

 await waitFor(() => {
 // It uses the default duration of 10
 expect(axios.post).toHaveBeenCalledWith('/pump/1/start', { duration: 10 });
 });
 });

 it('updates duration state via slider and uses configured flow rate for mL estimation', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({
 data: { pump1: 'stopped', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' },
 });
 }
 if (url === '/api/dosing_config') {
 return Promise.resolve({ data: { pump_flow_rate_ml_per_sec: 0.5 } });
 }
 return Promise.resolve({ data: {} });
 });

 render(<QuickPumpWidget />);
 
 await waitFor(() => {
 expect(screen.getByText('10s (~5.0 mL)')).toBeInTheDocument();
 });
 
 const slider = screen.getByRole('slider');
 fireEvent.change(slider, { target: { value: '25' } });
 
 expect(screen.getByText('25s (~12.5 mL)')).toBeInTheDocument();
 });

 it('preserves fault_status across pump_status_update and surfaces start errors', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/pump/status') {
 return Promise.resolve({
 data: {
 pump1: 'stopped',
 pump2: 'stopped',
 pump3: 'stopped',
 pump4: 'stopped',
 fault_status: {
 '3': { key: 3, label: 'pH UP (Pump 3)', is_suspended: true, failures: 2 },
 },
 },
 });
 }
 return Promise.resolve({ data: {} });
 });

 const { unmount } = render(<QuickPumpWidget />);

 await waitFor(() => {
 expect(screen.getByText(/Hardware fault: pump auto-dosing suspended/i)).toBeInTheDocument();
 });

 // Simulate socket pump_status_update without fault_status
 const pumpStatusHandler = mockOn.mock.calls.find(c => c[0] === 'pump_status_update')?.[1];
 act(() => {
 pumpStatusHandler({ pump1: 'running', pump2: 'stopped', pump3: 'stopped', pump4: 'stopped' });
 });

 // Fault warning should still be preserved
 expect(screen.getByText(/Hardware fault: pump auto-dosing suspended/i)).toBeInTheDocument();

 // Simulate 409 error on pump start
 axios.post.mockRejectedValueOnce({
 response: { status: 409, data: { error: 'Tank 2 is empty' } },
 });
 const pump2Btn = screen.getByText('Nutrient B').closest('button');
 await act(async () => {
 fireEvent.click(pump2Btn);
 });

 expect(screen.getByText('Tank 2 is empty')).toBeInTheDocument();

 // Verify scoped socket.off on unmount
 unmount();
 expect(mockOff).toHaveBeenCalledWith('telemetry_update', expect.any(Function));
 expect(mockOff).toHaveBeenCalledWith('pump_status_update', expect.any(Function));
 });
});
