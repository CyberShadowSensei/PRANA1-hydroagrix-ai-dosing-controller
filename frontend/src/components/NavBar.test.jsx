import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import NavBar from './NavBar';

describe('NavBar', () => {
 it('highlights active route using useLocation and updates on navigation', () => {
 render(
 <MemoryRouter initialEntries={['/dashboard']}>
 <NavBar />
 </MemoryRouter>
 );

 const dashboardLink = screen.getByText('Dashboard').closest('a');
 const settingsLink = screen.getByText('Settings').closest('a');

 expect(dashboardLink.className.split(/\s+/)).toContain('bg-slate-800/50');
 expect(settingsLink.className.split(/\s+/)).not.toContain('bg-slate-800/50');

 fireEvent.click(settingsLink);

 expect(settingsLink.className.split(/\s+/)).toContain('bg-slate-800/50');
 expect(dashboardLink.className.split(/\s+/)).not.toContain('bg-slate-800/50');
 });
});
