import { render, screen, fireEvent, act } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import axios from 'axios';
import PlantCamera from './PlantCamera';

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

describe('PlantCamera Component', () => {
 beforeEach(() => {
 vi.clearAllMocks();
 axios.get.mockResolvedValue({ status: 404, data: {} });
 axios.post.mockResolvedValue({ status: 200, data: {} });
 });

 it('unregisters all camera socket listeners with exact handler references when closing stream', async () => {
 await act(async () => {
 render(<PlantCamera />);
 });

 await act(async () => {
 fireEvent.click(screen.getByRole('button', { name: /Start Live Feed/i }));
 });

 const connectHandler = mockOn.mock.calls.find(c => c[0] === 'connect')?.[1];
 const frameHandler = mockOn.mock.calls.find(c => c[0] === 'camera_frame')?.[1];
 const errHandler = mockOn.mock.calls.find(c => c[0] === 'connect_error')?.[1];
 const discHandler = mockOn.mock.calls.find(c => c[0] === 'disconnect')?.[1];

 expect(frameHandler).toEqual(expect.any(Function));

 await act(async () => {
 fireEvent.click(screen.getByRole('button', { name: /Close live stream/i }));
 });

 expect(mockOff).toHaveBeenCalledWith('connect', connectHandler);
 expect(mockOff).toHaveBeenCalledWith('camera_frame', frameHandler);
 expect(mockOff).toHaveBeenCalledWith('connect_error', errHandler);
 expect(mockOff).toHaveBeenCalledWith('disconnect', discHandler);
 });
});
