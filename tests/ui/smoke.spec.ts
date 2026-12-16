import { test, expect } from '@playwright/test';
import { goToWizardStep } from './page-objects/app-startup';
import { createSharedAppSuite } from './fixtures/shared-app';

test.describe('Smoke Tests', () => {
    // Share a single booted page. No
    // reset callback: the fixture skips resets before the first test, so it
    // observes real startup state, and the later tests navigate to Step 2
    // themselves.
    const suite = createSharedAppSuite(test);

    test('web app loads and PyScript initializes', async () => {
        const page = suite.getPage();

        // Wait for the app to load
        await expect(page.locator('#navbar h1')).toContainText('PowerGenome System Design');

        // Check that the main navigation is present
        await expect(page.locator('.nav-steps')).toBeVisible();

        // Verify Step 1 (Regions) is initially active
        await expect(page.locator('#step-1')).toHaveClass(/active/);
    });

    test('can navigate between steps', async () => {
        const page = suite.getPage();
        await goToWizardStep(page, 2);
        await expect(page.locator('#step-1')).not.toHaveClass(/active/);

        // Verify Step 2 content is visible
        await expect(page.locator('#step-2 h2')).toContainText('Model Setup');
    });

    test('planning period editor initializes', async () => {
        const page = suite.getPage();
        await goToWizardStep(page, 2);

        // Verify planning period editor components are present
        await expect(page.locator('#planningPeriodEditor')).toBeVisible();
        await expect(page.locator('#planningPeriodRows')).toBeVisible();
        await expect(page.locator('#addPlanningPeriodBtn')).toBeVisible();

        // Should have at least one planning period row
        await expect(page.locator('#planningPeriodRows .planning-period-row')).toHaveCount(1);
    });

    test('box selection finishes when released outside the map', async () => {
        const page = suite.getPage();
        await goToWizardStep(page, 1);
        await page.locator('#boxModeBtn').click();
        await page.locator('#clearSelectionBtn').click();
        await expect(page.locator('#selectedCount')).toHaveText('0');

        const map = await page.locator('#map').boundingBox();
        if (!map) throw new Error('map not visible');
        // Drag from the map's top-right corner and release over the sidebar.
        await page.mouse.move(map.x + map.width - 5, map.y + 5);
        await page.mouse.down();
        await page.mouse.move(map.x + map.width / 2, map.y + map.height / 2, { steps: 5 });
        await page.mouse.move(map.x - 40, map.y + map.height - 5, { steps: 5 });
        await page.mouse.up();
        await expect(page.locator('#selectedCount')).toHaveText(
            await page.locator('#totalCount').innerText(),
        );
        await expect(page.locator('.selection-box')).toHaveCount(0);

        // Moving back over the map without a button held draws no box.
        await page.mouse.move(map.x + 10, map.y + map.height / 2);
        await page.mouse.move(map.x + map.width - 10, map.y + map.height / 2, { steps: 5 });
        await expect(page.locator('.selection-box')).toHaveCount(0);
        await page.locator('#clearSelectionBtn').click();
    });

    test('switches ReEDS base zones and exports matching region YAML', async () => {
        const page = suite.getPage();
        await goToWizardStep(page, 1);
        const baseZones = page.getByLabel('Base Zones', { exact: true });
        const total = page.locator('#totalCount');
        const yaml = page.locator('#yamlOut');

        await expect(baseZones).toHaveValue('z90');
        await expect(baseZones.locator('option')).toHaveCount(2);
        await page.locator('#selectAllBtn').click();
        await expect(page.locator('#selectedCount')).toHaveText('90');
        await baseZones.selectOption('z134');
        await expect(total).toHaveText('134');
        await expect(baseZones).toBeEnabled();
        await expect(page.locator('#selectedCount')).toHaveText('0');
        await baseZones.selectOption('z90');
        await expect(total).toHaveText('90');
        await expect(baseZones).toBeEnabled();
        await expect(page.locator('#nextToModelSetup')).toBeVisible();

        await page.locator('#manualModeBtn').click();
        const manualYaml = page.locator('#yamlRegionInput');
        await manualYaml.fill('zone_set: z134\nregion_aggregations:\n  PNW: [p1]\n');
        await page.locator('#parseYamlBtn').click();
        await expect(page.locator('#statusBox')).toHaveText(/This YAML uses z134/);
        await manualYaml.fill('zone_set: z90\nregion_aggregations:\n  PNW: [WA_W, WA_E]\n  OR: [OR_W, OR_E]\n');
        await page.locator('#parseYamlBtn').click();
        await page.locator('#finalizeManualBtn').click();
        await expect(yaml).toHaveValue(/zone_set: z90/);
        await expect(yaml).toHaveValue(/WA_W/);
        const download = page.waitForEvent('download');
        await page.locator('#downloadYamlBtn').click();
        expect((await download).suggestedFilename()).toBe('region_aggregations_z90.yml');

        await goToWizardStep(page, 3);
        await page.locator('#runPlantBtn').click();
        await expect(page.locator('#plantYamlOut')).toHaveValue(/num_clusters:/);

        await goToWizardStep(page, 6);
        await expect(async () => {
            await page.locator('#runESRBtn').click();
            await expect(page.locator('#esrCsvPreview')).toHaveValue(/PNW/, { timeout: 1000 });
        }).toPass({ timeout: 10000 });

        await goToWizardStep(page, 7);
        await expect(page.locator('#generateResourceGroupsBtn')).toBeEnabled();
        await goToWizardStep(page, 10);
        // Network costs for z90 are computed in the background after finalizing.
        await expect(async () => {
            await page.locator('#generateSettingsBtn').click();
            await page.locator('#settingsFileSelect').selectOption('data.yml');
            await expect(page.locator('#settingsYamlOut')).toHaveValue(
                /transmission_cost_table: network_costs_2r_western/,
                { timeout: 1000 },
            );
        }).toPass({ timeout: 30000 });

        await goToWizardStep(page, 1);
        await baseZones.selectOption('z134');
        await expect(total).toHaveText('134');
        await expect(baseZones).toBeEnabled();
        await expect(yaml).toHaveValue('');
        await manualYaml.fill('region_aggregations:\n  PNW: [p1, p2]\n');
        await page.locator('#parseYamlBtn').click();
        await page.locator('#finalizeManualBtn').click();
        await expect(yaml).toHaveValue(/zone_set: z134/);
        await expect(page.locator('#nextToModelSetup')).toBeVisible();
        await goToWizardStep(page, 2);
    });
});
