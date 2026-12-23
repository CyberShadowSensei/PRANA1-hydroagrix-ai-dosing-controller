import { render, screen, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import Temperature from './Temperature';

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

vi.mock('recharts', async () => {
 const actual = await vi.importActual('recharts');
 return {
 ...actual,
 ResponsiveContainer: ({ children }) => <div>{children}</div>,
 LineChart: () => <div data-testid="line-chart" />,
 };
});

describe('Temperature Component', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockResolvedValue({ data: { temperature_humidity_data: [] } });
 });

 it('registers and unregisters scoped telemetry_update socket handler on unmount', async () => {
 let unmount;
 await act(async () => {
 ({ unmount } = render(<Temperature />));
 });

 const registeredHandler = mockOn.mock.calls.find(c => c[0] === 'telemetry_update')?.[1];
 expect(registeredHandler).toEqual(expect.any(Function));

 act(() => {
 registeredHandler({ temperature: 25.3, humidity: 62.1 });
 });
 expect(screen.getByText('25.3')).toBeInTheDocument();
 expect(screen.getByText('62.1')).toBeInTheDocument();

 unmount();
 expect(mockOff).toHaveBeenCalledWith('telemetry_update', registeredHandler);
 });
});
