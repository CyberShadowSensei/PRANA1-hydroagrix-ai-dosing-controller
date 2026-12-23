import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import React from 'react';
import PresetManagerModal, { STAGE_KEYS } from './PresetManagerModal';

describe('PresetManagerModal', () => {
 const mockOnSave = vi.fn();
 const mockOnClose = vi.fn();

 beforeEach(() => {
 vi.clearAllMocks();
 });

 it('renders null when isOpen is false', () => {
 const { container } = render(
 <PresetManagerModal isOpen={false} onClose={mockOnClose} onSave={mockOnSave} />
 );
 expect(container.firstChild).toBeNull();
 });

 it('renders 3-phase growth duration input fields when isOpen is true', () => {
 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} onSave={mockOnSave} />
 );

 expect(screen.getByText('Add a New Plant')).toBeInTheDocument();
 expect(screen.getByText('1. Seedling / Germination')).toBeInTheDocument();
 expect(screen.getByText('2. Vegetative Growth')).toBeInTheDocument();
 expect(screen.getByText('3. Harvesting / Maturity')).toBeInTheDocument();

 // Check for duration inputs for all 3 canonical phases
 STAGE_KEYS.forEach(stage => {
 const durationInput = screen.getByTitle(`${stage} Duration (Days)`);
 expect(durationInput).toBeInTheDocument();
 expect(durationInput).toHaveAttribute('type', 'number');
 expect(durationInput).toHaveAttribute('required');
 });
 });

 it('blocks browser form validation when phase duration input is empty', () => {
 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} onSave={mockOnSave} />
 );

 STAGE_KEYS.forEach(stage => {
 const durationInput = screen.getByTitle(`${stage} Duration (Days)`);
 expect(durationInput.checkValidity()).toBe(true);

 fireEvent.change(durationInput, { target: { value: '' } });
 expect(durationInput.checkValidity()).toBe(false);
 expect(durationInput.validity.valueMissing).toBe(true);
 });
 });

 it('calculates cumulative start_day values upon form submission', async () => {
 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} onSave={mockOnSave} />
 );

 // Fill plant name
 const nameInput = screen.getByPlaceholderText(/Enter plant name/i);
 fireEvent.change(nameInput, { target: { value: 'Test Tomato' } });

 // Set durations: Seedling=10, Vegetative=25, Harvesting=20
 const seedlingDuration = screen.getByTitle('Seedling Duration (Days)');
 const vegDuration = screen.getByTitle('Vegetative Duration (Days)');
 const harvestDuration = screen.getByTitle('Harvesting Duration (Days)');

 fireEvent.change(seedlingDuration, { target: { value: '10' } });
 fireEvent.change(vegDuration, { target: { value: '25' } });
 fireEvent.change(harvestDuration, { target: { value: '20' } });

 // Submit form
 const saveButton = screen.getByRole('button', { name: /Save Plant/i });
 await act(async () => {
 fireEvent.click(saveButton);
 });

 expect(mockOnSave).toHaveBeenCalledTimes(1);
 const payload = mockOnSave.mock.calls[0][0];

 expect(payload.name).toBe('Test Tomato');
 expect(payload.stages.Seedling.duration_days).toBe(10);
 expect(payload.stages.Seedling.start_day).toBe(0);

 expect(payload.stages.Vegetative.duration_days).toBe(25);
 expect(payload.stages.Vegetative.start_day).toBe(10);

 expect(payload.stages.Harvesting.duration_days).toBe(20);
 expect(payload.stages.Harvesting.start_day).toBe(35);
 });

 it('allows selecting Green Chilli avatar image when creating a preset', async () => {
 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} onSave={mockOnSave} />
 );

 const nameInput = screen.getByPlaceholderText(/Enter plant name/i);
 fireEvent.change(nameInput, { target: { value: 'Green Chilli Custom' } });

 const chilliAvatar = screen.getByAltText('Green Chilli');
 fireEvent.click(chilliAvatar.closest('div'));

 const saveButton = screen.getByRole('button', { name: /Save Plant/i });
 await act(async () => {
 fireEvent.click(saveButton);
 });

 expect(mockOnSave).toHaveBeenCalledTimes(1);
 const payload = mockOnSave.mock.calls[0][0];
 expect(payload.image_url).toBe('/images/green_chilli.jpg');
 });

 it('populates fields when editing an existing preset', () => {
 const presetToEdit = {
 id: 1,
 name: 'Basil Special',
 image: '/images/Herb.webp',
 stages: {
 Seedling: { ec: { min: 1.0, max: 1.4 }, ph: { min: 5.8, max: 6.2 }, duration_days: 8, start_day: 0 },
 Vegetative: { ec: { min: 1.5, max: 2.1 }, ph: { min: 5.8, max: 6.5 }, duration_days: 18, start_day: 8 },
 Harvesting: { ec: { min: 1.8, max: 2.4 }, ph: { min: 6.0, max: 6.5 }, duration_days: 22, start_day: 26 }
 }
 };

 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} presetToEdit={presetToEdit} onSave={mockOnSave} />
 );

 expect(screen.getByText('Edit Plant Settings')).toBeInTheDocument();
 expect(screen.getByDisplayValue('Basil Special')).toBeInTheDocument();
 expect(screen.getByDisplayValue('8')).toBeInTheDocument();
 expect(screen.getByDisplayValue('18')).toBeInTheDocument();
 expect(screen.getByDisplayValue('22')).toBeInTheDocument();
 });

 it('preserves buffer_days and Maturity third-stage key when editing a preset', async () => {
 const chilliPreset = {
 id: 7,
 name: 'Green Chilli',
 image: '/images/green_chilli.jpg',
 is_continuous_harvest: true,
 stages: {
 Seedling: { ec: { min: 0.8, max: 1.2 }, ph: { min: 5.5, max: 6.2 }, duration_days: 21, buffer_days: 3, start_day: 0 },
 Vegetative: { ec: { min: 1.5, max: 2.2 }, ph: { min: 5.8, max: 6.5 }, duration_days: 25, buffer_days: 4, start_day: 24 },
 Maturity: { ec: { min: 2.0, max: 2.8 }, ph: { min: 5.8, max: 6.5 }, duration_days: 57, buffer_days: 0, start_day: 53 },
 },
 };

 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} presetToEdit={chilliPreset} onSave={mockOnSave} />
 );

 const saveButton = screen.getByRole('button', { name: /Save Plant/i });
 await act(async () => {
 fireEvent.click(saveButton);
 });

 expect(mockOnSave).toHaveBeenCalledTimes(1);
 const payload = mockOnSave.mock.calls[0][0];
 expect(payload.is_continuous_harvest).toBe(true);
 expect(payload.stages.Seedling.buffer_days).toBe(3);
 expect(payload.stages.Vegetative.buffer_days).toBe(4);
 expect(payload.stages.Vegetative.start_day).toBe(24);
 expect(payload.stages.Maturity).toBeDefined();
 expect(payload.stages.Harvesting).toBeUndefined();
 expect(payload.stages.Maturity.start_day).toBe(53);
 expect(payload.stages.Maturity.buffer_days).toBe(0);
 });

 it('allows typing decimal values cleanly and validates min <= max', async () => {
 render(
 <PresetManagerModal isOpen={true} onClose={mockOnClose} onSave={mockOnSave} />
 );

 const nameInput = screen.getByPlaceholderText(/Enter plant name/i);
 fireEvent.change(nameInput, { target: { value: 'Decimal Crop' } });

 const seedlingMinEc = screen.getByTitle('Seedling Min EC');
 const seedlingMaxEc = screen.getByTitle('Seedling Max EC');

 fireEvent.change(seedlingMinEc, { target: { value: '0.05' } });
 expect(seedlingMinEc.value).toBe('0.05');
 fireEvent.change(seedlingMinEc, { target: { value: '0.85' } });
 fireEvent.blur(seedlingMinEc);
 expect(seedlingMinEc.value).toBe('0.85');

 // Invalid min > max should block onSave and render alert
 fireEvent.change(seedlingMinEc, { target: { value: '2.5' } });
 fireEvent.change(seedlingMaxEc, { target: { value: '1.2' } });

 const saveButton = screen.getByRole('button', { name: /Save Plant/i });
 await act(async () => {
 fireEvent.click(saveButton);
 });

 expect(mockOnSave).not.toHaveBeenCalled();
 expect(screen.getByRole('alert')).toHaveTextContent(/Invalid EC range for Seedling/i);

 // Fix range and save
 fireEvent.change(seedlingMinEc, { target: { value: '0.85' } });
 await act(async () => {
 fireEvent.click(saveButton);
 });

 expect(mockOnSave).toHaveBeenCalledTimes(1);
 expect(mockOnSave.mock.calls[0][0].stages.Seedling.ec.min).toBe(0.85);
 });
});
