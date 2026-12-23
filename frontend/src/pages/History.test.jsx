import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import History from './History';

vi.mock('axios');

describe('History Page', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url === '/get_temperature_humidity_history') {
 return Promise.resolve({
 data: {
 temperature_humidity_data: [
 { date: '2026-10-15 08:00:00 IST', temperature: 22.0, humidity: 55.0 },
 { date: '2026-10-15 14:00:00 IST', temperature: 25.0, humidity: 60.0 },
 ],
 },
 });
 }
 if (url === '/get_moisture_data') {
 return Promise.resolve({
 data: {
 moisture_data: [
 { date: '2026-10-15 10:00:00 IST', moisture_level: 500, state: null },
 ],
 },
 });
 }
 if (url === '/get_tds_history') {
 return Promise.resolve({
 data: {
 tds_data: [
 { date: '2026-10-15 12:00:00 IST', tds_value: 1.6 },
 ],
 },
 });
 }
 if (url === '/get_ph_history') {
 return Promise.resolve({
 data: {
 ph_data: [
 { timestamp: '2026-10-15 13:00:00 IST', ph_value: 6.3 },
 ],
 },
 });
 }
 return Promise.resolve({ data: {} });
 });
 });

 it('renders safely with null moisture state and parses IST dates with ISO T separator', async () => {
 await act(async () => {
 render(<History />);
 });

 expect(screen.getByText('Unknown')).toBeInTheDocument();
 // Temperature entries sorted newest first (14:00 before 08:00)
 const tempTimes = screen.getAllByText(/2026-10-15 \d{2}:00:00 IST/);
 expect(tempTimes[0].textContent).toBe('2026-10-15 14:00:00 IST');
 });

 it('handles CSV blob download cleanly and skips empty/JSON responses safely', async () => {
 const createObjectURLSpy = vi.fn(() => 'blob:mock-url');
 const revokeObjectURLSpy = vi.fn();
 window.URL.createObjectURL = createObjectURLSpy;
 window.URL.revokeObjectURL = revokeObjectURLSpy;

 await act(async () => {
 render(<History />);
 });

 // Valid CSV blob
 const csvBlob = new Blob(['col1,col2\n1,2'], { type: 'text/csv' });
 axios.get.mockResolvedValueOnce({ status: 200, data: csvBlob });

 const downloadBtn = screen.getByRole('button', { name: /Download CSV/i });
 await act(async () => {
 fireEvent.click(downloadBtn);
 });

 expect(createObjectURLSpy).toHaveBeenCalledWith(csvBlob);
 expect(revokeObjectURLSpy).toHaveBeenCalledWith('blob:mock-url');

 // JSON blob should NOT trigger object URL download
 createObjectURLSpy.mockClear();
 const jsonBlob = new Blob([JSON.stringify({ message: 'queued' })], { type: 'application/json' });
 jsonBlob.text = vi.fn().mockResolvedValue(JSON.stringify({ message: 'queued' }));
 axios.get.mockResolvedValueOnce({ status: 200, data: jsonBlob });

 await act(async () => {
 fireEvent.click(downloadBtn);
 });

 expect(createObjectURLSpy).not.toHaveBeenCalled();
 });
});
