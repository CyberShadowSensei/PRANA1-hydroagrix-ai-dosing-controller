import { render, screen, fireEvent, act, waitFor } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import axios from 'axios';
import PlantPresets, { ManageProgressModal } from './PlantPresets';

const { mockOn, mockOff } = vi.hoisted(() => ({
 mockOn: vi.fn(),
 mockOff: vi.fn(),
}));

vi.mock('../socket', () => ({
 default: {
 on: mockOn,
 off: mockOff,
 }
}));

vi.mock('axios', () => {
 const mockAxios = vi.fn();
 mockAxios.get = vi.fn();
 mockAxios.post = vi.fn();
 mockAxios.put = vi.fn();
 mockAxios.delete = vi.fn();
 return { default: mockAxios };
});

describe('PlantPresets & ManageProgressModal', () => {
 const mockPresets = [
 {
 id: 1,
 name: 'Tomato',
 image: '/images/tomato.jpg',
 stages: {
 Seedling: { ec: { min: 0.8, max: 1.2 }, ph: { min: 5.5, max: 6.5 }, duration_days: 10, start_day: 0 },
 Vegetative: { ec: { min: 1.4, max: 2.0 }, ph: { min: 5.8, max: 6.8 }, duration_days: 25, start_day: 10 },
 Harvesting: { ec: { min: 1.8, max: 2.5 }, ph: { min: 6.0, max: 6.5 }, duration_days: 30, start_day: 35 }
 }
 }
 ];

 const mockPlantStatus = {
 plant_name: 'Tomato',
 plant_stage: 'Vegetative',
 state: true
 };

 const mockCycleStatus = {
 active: true,
 day: 15,
 phase: 'Vegetative',
 phase_source: 'Schedule',
 next_phase_name: 'Harvesting',
 expected_transition_day: 'Day 35 (in 20 day(s))'
 };

 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockImplementation((url) => {
 if (url === '/api/presets') return Promise.resolve({ status: 200, data: mockPresets });
 if (url === '/get_plant_status') return Promise.resolve({ status: 200, data: mockPlantStatus });
 if (url === '/get_grow_cycle_status') return Promise.resolve({ status: 200, data: mockCycleStatus });
 if (url === '/api/preset_logs') return Promise.resolve({ status: 200, data: [] });
 return Promise.resolve({ status: 200, data: [] });
 });
 axios.post.mockImplementation((url) => {
 if (url === '/update_grow_cycle_progress') {
 return Promise.resolve({
 status: 200,
 data: {
 status: 'success',
 message: 'Grow cycle progress updated successfully',
 current_day: 20,
 plant_stage: 'Vegetative'
 }
 });
 }
 return Promise.resolve({ status: 200, data: {} });
 });
 });

 it('renders plant presets catalog with 3-phase duration info', async () => {
 await act(async () => {
 render(<PlantPresets />);
 });

 expect(screen.getByText('Plant Presets')).toBeInTheDocument();
 expect(screen.getAllByText('Tomato').length).toBeGreaterThan(0);

 // Verify 3 canonical phase labels are rendered in the card grid
 expect(screen.getAllByText('Seedling').length).toBeGreaterThan(0);
 expect(screen.getAllByText('Vegetative').length).toBeGreaterThan(0);
 expect(screen.getAllByText('Harvesting').length).toBeGreaterThan(0);

 // Verify duration info is rendered
 expect(screen.getByText('10 Days')).toBeInTheDocument();
 expect(screen.getByText('25 Days')).toBeInTheDocument();
 expect(screen.getByText('30 Days')).toBeInTheDocument();
 });

 it('renders Manage Progress button when active plant cycle exists', async () => {
 await act(async () => {
 render(<PlantPresets />);
 });

 const manageProgressBtn = screen.getByRole('button', { name: /Manage Progress/i });
 expect(manageProgressBtn).toBeInTheDocument();
 });

 it('opens ManageProgressModal and submits progress update to API', async () => {
 await act(async () => {
 render(<PlantPresets />);
 });

 const manageProgressBtn = screen.getByRole('button', { name: /Manage Progress/i });
 await act(async () => {
 fireEvent.click(manageProgressBtn);
 });

 expect(screen.getByText('Manage Grow Cycle Progress')).toBeInTheDocument();
 expect(screen.getByDisplayValue('15')).toBeInTheDocument();

 // Change day to 20 and phase to Harvesting
 const dayInput = screen.getByLabelText('Current Cycle Day');
 const phaseSelect = screen.getByLabelText('Growth Phase');

 fireEvent.change(dayInput, { target: { value: '20' } });
 fireEvent.change(phaseSelect, { target: { value: 'Harvesting' } });

 const submitBtn = screen.getByRole('button', { name: /Update Progress/i });
 await act(async () => {
 fireEvent.click(submitBtn);
 });

 expect(axios.post).toHaveBeenCalledWith('/update_grow_cycle_progress', {
 day: 20,
 phase: 'Harvesting',
 plant_stage: 'Harvesting'
 });
 });

 it('renders Green Chilli preset with Maturity stage mapped to Harvesting card', async () => {
 axios.get.mockImplementation((url) => {
 if (url === '/api/presets') {
 return Promise.resolve({
 status: 200,
 data: [
 {
 id: 7,
 name: 'Green Chilli',
 image: '/images/green_chilli.jpg',
 is_continuous_harvest: true,
 stages: {
 Seedling: { ec: { min: 0.8, max: 1.2 }, ph: { min: 5.5, max: 6.2 }, duration_days: 21, buffer_days: 3, start_day: 0 },
 Vegetative: { ec: { min: 1.5, max: 2.2 }, ph: { min: 5.8, max: 6.5 }, duration_days: 25, buffer_days: 4, start_day: 24 },
 Maturity: { ec: { min: 2.0, max: 2.8 }, ph: { min: 5.8, max: 6.5 }, duration_days: 57, buffer_days: 0, start_day: 53 }
 }
 }
 ]
 });
 }
 if (url === '/get_plant_status') return Promise.resolve({ status: 200, data: { plant_name: '', plant_stage: 'Idle', state: false } });
 if (url === '/get_grow_cycle_status') return Promise.resolve({ status: 200, data: { active: false } });
 if (url === '/api/preset_logs') return Promise.resolve({ status: 200, data: [] });
 return Promise.resolve({ status: 200, data: [] });
 });

 await act(async () => {
 render(<PlantPresets />);
 });

 expect(screen.getByText('Green Chilli')).toBeInTheDocument();
 expect(screen.getByText('0.8 - 1.2')).toBeInTheDocument();
 expect(screen.getByText('1.5 - 2.2')).toBeInTheDocument();
 expect(screen.getByText('2 - 2.8')).toBeInTheDocument();
 expect(screen.getByText('57 Days')).toBeInTheDocument();
 });

 it('ManageProgressModal direct unit test for props and callbacks', async () => {
 const mockOnClose = vi.fn();
 const mockOnProgressUpdated = vi.fn();

 render(
 <ManageProgressModal
 isOpen={true}
 onClose={mockOnClose}
 cycleStatus={{ day: 12, phase: 'Seedling' }}
 plantStatus={{ plant_name: 'Lettuce' }}
 onProgressUpdated={mockOnProgressUpdated}
 />
 );

 expect(screen.getByDisplayValue('12')).toBeInTheDocument();
 expect(screen.getByDisplayValue('Seedling')).toBeInTheDocument();

 const submitBtn = screen.getByRole('button', { name: /Update Progress/i });
 await act(async () => {
 fireEvent.click(submitBtn);
 });

 expect(axios.post).toHaveBeenCalledWith('/update_grow_cycle_progress', {
 day: 12,
 phase: 'Seedling',
 plant_stage: 'Seedling'
 });

 await waitFor(() => {
 expect(mockOnProgressUpdated).toHaveBeenCalled();
 expect(mockOnClose).toHaveBeenCalled();
 });
 });

 it('accepts HTTP 201 when creating a new preset via Add Custom modal', async () => {
 axios.mockResolvedValueOnce({ status: 201, data: { message: 'Preset added successfully' } });

 await act(async () => {
 render(<PlantPresets />);
 });

 const addBtn = screen.getByRole('button', { name: /Add Custom/i });
 fireEvent.click(addBtn);

 const nameInput = screen.getByPlaceholderText(/Enter plant name/i);
 fireEvent.change(nameInput, { target: { value: 'New Mint' } });

 const saveBtn = screen.getByRole('button', { name: /Save Plant/i });
 await act(async () => {
 fireEvent.click(saveBtn);
 });

 expect(axios).toHaveBeenCalledWith(expect.objectContaining({
 url: '/api/presets',
 method: 'post',
 }));
 expect(screen.queryByText('Add a New Plant')).not.toBeInTheDocument();
 });

 it('preserves Maturity phase in ManageProgressModal instead of forcing Harvesting', () => {
 const mockOnClose = vi.fn();
 const mockOnProgressUpdated = vi.fn();
 const greenChilliPreset = {
 id: 7,
 name: 'Green Chilli',
 stages: {
 Seedling: { ec: { min: 0.8, max: 1.2 }, ph: { min: 5.5, max: 6.2 }, duration_days: 21, start_day: 0 },
 Vegetative: { ec: { min: 1.5, max: 2.2 }, ph: { min: 5.8, max: 6.5 }, duration_days: 25, start_day: 24 },
 Maturity: { ec: { min: 2.0, max: 2.8 }, ph: { min: 5.8, max: 6.5 }, duration_days: 57, start_day: 53 },
 },
 };

 render(
 <ManageProgressModal
 isOpen={true}
 onClose={mockOnClose}
 cycleStatus={{ day: 55, phase: 'Maturity' }}
 plantStatus={{ plant_name: 'Green Chilli', plant_stage: 'Maturity' }}
 activePreset={greenChilliPreset}
 onProgressUpdated={mockOnProgressUpdated}
 />
 );

 const phaseSelect = screen.getByLabelText('Growth Phase');
 expect(phaseSelect.value).toBe('Maturity');
 expect(screen.getByRole('option', { name: 'Maturity' })).toBeInTheDocument();
 expect(screen.queryByRole('option', { name: 'Harvesting' })).not.toBeInTheDocument();
 });

 it('awaits POST before GET /get_grow_cycle_status in endGrowCycle and setActivePlant and resets isAutomatic', async () => {
 const callOrder = [];
 axios.post.mockImplementation((url) => {
 callOrder.push(`POST:${url}`);
 return Promise.resolve({ status: 200, data: { plant_name: 'Tomato', plant_stage: 'Seedling', state: false } });
 });
 axios.get.mockImplementation((url) => {
 callOrder.push(`GET:${url}`);
 if (url === '/api/presets') return Promise.resolve({ status: 200, data: mockPresets });
 if (url === '/get_plant_status') return Promise.resolve({ status: 200, data: mockPlantStatus });
 if (url === '/get_grow_cycle_status') {
 const completed = callOrder.includes('POST:/complete_cycle');
 return Promise.resolve({ status: 200, data: completed ? { active: false } : mockCycleStatus });
 }
 return Promise.resolve({ status: 200, data: [] });
 });

 await act(async () => {
 render(<PlantPresets />);
 });

 callOrder.length = 0;
 const endBtn = screen.getByRole('button', { name: /End Cycle/i });
 await act(async () => {
 fireEvent.click(endBtn);
 });

 expect(callOrder.indexOf('POST:/complete_cycle')).toBeLessThan(
 callOrder.indexOf('GET:/get_grow_cycle_status')
 );
 expect(screen.getByText('Manual Override')).toBeInTheDocument();

 callOrder.length = 0;
 const startBtn = screen.getByRole('button', { name: /Start Grow Cycle/i });
 await act(async () => {
 fireEvent.click(startBtn);
 });
 expect(callOrder.indexOf('POST:/set_active_plant')).toBeLessThan(
 callOrder.indexOf('GET:/get_grow_cycle_status')
 );
 });

 it('updates plantStatus on grow_cycle_update socket event', async () => {
 await act(async () => {
 render(<PlantPresets />);
 });

 const socketHandler = mockOn.mock.calls.find(c => c[0] === 'grow_cycle_update')?.[1];
 expect(socketHandler).toBeDefined();

 act(() => {
 socketHandler({
 active: true,
 day: 36,
 phase: 'Harvesting',
 is_automatic: false,
 });
 });

 expect(screen.getByText('Manual Override')).toBeInTheDocument();

 act(() => {
 socketHandler({
 active: false,
 day: 0,
 phase: 'None',
 is_automatic: false,
 });
 });

 expect(screen.getByText('None selected')).toBeInTheDocument();
 });
});
