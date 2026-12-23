import { render, screen, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import DataLog from './DataLog';

vi.mock('axios');

describe('DataLog Page', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 });

 it('maps temperature_humidity_data date field instead of showing dash or 1970 sorting', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/get_pump_logs') {
 return Promise.resolve({
 data: {
 pump_logs: [
 { pump_name: 'Pump 1', duration: 3.0, trigger_type: 'Automatic', timestamp: '2026-10-15 10:00:00 IST' },
 ],
 },
 });
 }
 if (url === '/get_ph_history') {
 return Promise.resolve({
 data: {
 ph_data: [
 { ph_value: 6.2, timestamp: '2026-10-15 11:00:00 IST' },
 ],
 },
 });
 }
 if (url === '/get_tds_history') {
 return Promise.resolve({
 data: {
 tds_data: [
 { tds_value: 1.8, date: '2026-10-15 12:00:00 IST' },
 ],
 },
 });
 }
 if (url === '/get_temperature_humidity_history') {
 return Promise.resolve({
 data: {
 temperature_humidity_data: [
 { temperature: 24.5, humidity: 60.0, date: '2026-10-15 14:30:00 IST' },
 ],
 },
 });
 }
 return Promise.resolve({ data: {} });
 });

 await act(async () => {
 render(<DataLog />);
 });

 const rows = screen.getAllByRole('row');
 // Header + 4 data rows; newest row (index 1) must be the 14:30 TEMP row, NOT sorted to bottom as 1970!
 expect(rows).toHaveLength(5);
 expect(rows[1]).toHaveTextContent('TEMP');
 expect(rows[1]).toHaveTextContent('24.5');
 expect(rows[1]).not.toHaveTextContent('— 24.5');
 expect(rows[1].querySelector('td')?.textContent).not.toBe('—');
 });
});
