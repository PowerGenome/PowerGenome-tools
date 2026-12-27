import { test, expect, Page } from '@playwright/test';
import { goToWizardStep } from './page-objects/app-startup';
import { createSharedAppSuite } from './fixtures/shared-app';

// Two z90 model regions defined through the manual YAML input.
const REGIONS_YAML = `region_aggregations:
  CAISO: [CA_N, CA_S, CA_LA, CA_SE]
  NW: [WA_W, WA_E, OR_W, OR_E]
`;

async function defineRegions(page: Page, yamlText: string) {
    await goToWizardStep(page, 1);
    await page.evaluate(() => (window as any).toggleRegionMode(true));
    if ((await page.locator('#manualRegionCount').textContent())?.trim() !== '0') {
        page.once('dialog', (dialog) => dialog.accept());
        await page.locator('#clearManualRegionsBtn').click();
        await expect(page.locator('#manualRegionCount')).toHaveText('0');
    }
    await page.locator('#yamlRegionInput').fill(yamlText);
    await page.locator('#parseYamlBtn').click();
    await expect(page.locator('#manualRegionCount')).not.toHaveText('0');
    await page.locator('#finalizeManualBtn').click();
}

test.describe('Weather Years step', () => {
    const suite = createSharedAppSuite(test, { resetMode: 'reload' });

    test('asks for regions before ranking', async () => {
        const page = suite.getPage();
        await goToWizardStep(page, 9);
        await expect(page.locator('#step-9 h2')).toContainText('Weather Years');
        await expect(page.locator('#weatherYearStatus')).toContainText('Define model regions');
        await expect(page.locator('#weatherYearPreview')).toContainText('all 15 years');
    });

    test('ranks years, uses a set, and writes weather_year to data.yml', async () => {
        const page = suite.getPage();
        await defineRegions(page, REGIONS_YAML);
        await goToWizardStep(page, 9);
        await expect(page.locator('#weatherYearStatus')).toContainText('2 model region');

        await page.locator('#runWeatherYearsBtn').click();
        await expect(page.locator('#weatherYearStatus')).toHaveClass(/success/, { timeout: 120000 });
        const bestCards = page.locator('.wy-card:not(.wy-card-robust)');
        await expect(bestCards).toHaveCount(3);
        await expect(page.locator('#weatherYearResults')).toContainText('Single-year ranking');
        // The robustness check is on by default.
        await expect(page.locator('#weatherYearResults')).toContainText('Robustness across settings');

        // "Use" on the best 2-year set fills the input and preview.
        const twoYears = (await bestCards.nth(1).locator('.wy-years').textContent())!.trim();
        await bestCards.nth(1).getByRole('button', { name: 'Use' }).click();
        await expect(page.locator('#weatherYearSelection')).toHaveValue(twoYears);
        const setting = `weather_year: [${twoYears}]`;
        await expect(page.locator('#weatherYearPreview')).toHaveText(setting);

        // The demand chart follows the chosen years, by option and by region.
        const demand = page.locator('#weatherYearDemand');
        const tables = demand.locator('.wy-demand-table');
        await expect(demand).toContainText(`By model region: ${twoYears}`);
        await expect(tables.nth(1).locator('tbody tr')).toHaveCount(2);
        await demand.getByLabel('Show every single year').check();
        await demand.getByRole('button', { name: /^2022/ }).click();
        await expect(demand).toContainText('By model region: 2022');
        await expect(demand.locator('button[aria-pressed="true"]')).toBeFocused();
        await demand.locator('#weatherDemandSort').selectOption('name');
        await expect(tables.nth(1).locator('tbody th').first()).toHaveText('CAISO');
        await tables.nth(1).locator('.wy-strip').first().hover();
        await expect(page.locator('#weatherDemandTip')).toContainText('TWh');
        // Exploring the chart doesn't change the years to export.
        await expect(page.locator('#weatherYearSelection')).toHaveValue(twoYears);

        // Invalid years are flagged.
        await page.locator('#weatherYearSelection').fill('2014');
        await expect(page.locator('#weatherYearPreview')).toHaveClass(/error/);
        await page.locator('#weatherYearSelection').fill(twoYears);

        await goToWizardStep(page, 10);
        await page.locator('#generateSettingsBtn').click();
        await page.locator('#settingsFileSelect').selectOption('data.yml');
        await expect(page.locator('#settingsYamlOut')).toHaveValue(new RegExp(`\\n${setting.replace(/[[\]]/g, '\\$&')}\\n`));
    });

    test('warns about known demand undercounts in Texas', async () => {
        const page = suite.getPage();
        await defineRegions(page, 'region_aggregations:\n  ERCOT: [TX_N, TX_HOU, TX_S, TX_W]\n');
        await goToWizardStep(page, 9);
        await page.locator('#runWeatherYearsBtn').click();
        await expect(page.locator('#weatherYearStatus')).toHaveClass(/success/, { timeout: 120000 });
        const results = page.locator('#weatherYearResults');
        await expect(results.locator('.wy-undercount-warning')).toHaveCount(1);
        await expect(results.locator('.wy-undercount-warning')).toContainText('Winter Storm Uri');
        await expect(results).toContainText('Known demand undercounts');

        await page.locator('#weatherYearSelection').fill('2019, 2021');
        await expect(page.locator('#weatherYearUndercounts')).toContainText('Peak demand may be understated');
        await page.locator('#weatherYearSelection').fill('2019');
        await expect(page.locator('#weatherYearUndercounts')).toBeEmpty();
    });

    test('flags results as stale when regions change', async () => {
        const page = suite.getPage();
        await defineRegions(page, REGIONS_YAML);
        await goToWizardStep(page, 9);
        await page.locator('#runWeatherYearsBtn').click();
        await expect(page.locator('#weatherYearStatus')).toHaveClass(/success/, { timeout: 120000 });

        await defineRegions(page, 'region_aggregations:\n  CAISO: [CA_N, CA_S]\n');
        await goToWizardStep(page, 9);
        await expect(page.locator('#weatherYearStatus')).toContainText('changed since this ranking');
    });
});
