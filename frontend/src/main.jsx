/** Bootstrap the React application against the permanent VM gateway. */
import {StrictMode} from "react";
import {createRoot} from "react-dom/client";
import "./index.css";
import App from "./App.jsx";
import {restoreReloadIndicator} from "./pullToRefresh.js";
import {initializeApiUrl, installApiFetchRecovery} from "./api.js";

const rootElement = document.getElementById("root");

if (!rootElement) {
    throw new Error('Could not find the root element with id "root".');
}

async function startApplication() {
    restoreReloadIndicator();
    installApiFetchRecovery();
    await initializeApiUrl();
    createRoot(rootElement).render(
        <StrictMode>
            <App/>
        </StrictMode>,
    );
}

void startApplication();
