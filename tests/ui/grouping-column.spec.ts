/**
 * Tests for the Grouping Column selector (#groupingColumn) in the Regions step.
 *
 * Both ReEDS zone sets use only the columns in their own ReEDS hierarchy file,
 * and both default to NERC (nercr).
 */

import { test, expect } from '@playwright/test';
import { createSharedAppSuite } from './fixtures/shared-app';

const REEDS_COLUMNS = ['transgrp', 'transreg', 'nercr', 'interconnect', 'st'];

test.describe('Grouping Column selector', () => {
    const suite = createSharedAppSuite(test);

    const groupingSelect = () => suite.getPage().locator('#groupingColumn');

    test('nercr is selected by default for the default z90 base zones', async () => {
        await expect(groupingSelect()).toHaveValue('nercr');
    });

    test('offers only the ReEDS hierarchy columns', async () => {
        const values = await groupingSelect().locator('option').evaluateAll(
            (options) => options.map((option) => (option as HTMLOptionElement).value),
        );
        expect(values).toEqual(REEDS_COLUMNS);
    });

    test('nercr option is labeled NERC', async () => {
        await expect(groupingSelect().locator('option[value="nercr"]')).toHaveText('NERC (nercr)');
    });

    test('can switch grouping to transgrp without error', async () => {
        await groupingSelect().selectOption('transgrp');
        await expect(groupingSelect()).toHaveValue('transgrp');
    });

    test('z134 base zones also select nercr by default', async () => {
        const page = suite.getPage();
        await page.getByLabel('Base Zones', { exact: true }).selectOption('z134');
        await expect(page.locator('#totalCount')).toHaveText('134', { timeout: 30000 });
        await expect(groupingSelect()).toHaveValue('nercr');
        for (const value of REEDS_COLUMNS) {
            await expect(groupingSelect().locator(`option[value="${value}"]`)).toBeEnabled();
        }
    });
});
