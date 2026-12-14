package org.booklore.controller;

import org.booklore.config.security.service.AuthenticationService;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.server.ResponseStatusException;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.Map;

@RestController
@RequestMapping("/api/v1/booknode-module")
@PreAuthorize("@securityUtil.canEditMetadata() or @securityUtil.isAdmin()")
public class BooknodeModuleController {
    private final AuthenticationService authentication;
    private final HttpClient client;
    private final String secret;
    private final String moduleUrl;

    public BooknodeModuleController(AuthenticationService authentication,
                                    @Value("${BOOKNODE_MODULE_SECRET:}") String secret,
                                    @Value("${BOOKNODE_MODULE_PORT:6061}") int port) {
        this.authentication = authentication;
        this.secret = secret;
        this.moduleUrl = "http://127.0.0.1:" + port;
        this.client = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(3))
                .followRedirects(HttpClient.Redirect.NEVER).build();
    }

    @GetMapping("/enabled")
    public Map<String, Boolean> enabled() {
        return Map.of("enabled", secret.matches("[a-zA-Z0-9_-]{32,128}"));
    }

    @GetMapping("/state")
    public ResponseEntity<byte[]> state(@RequestHeader(HttpHeaders.AUTHORIZATION) String authorization) {
        return forward("/state", authorization, null);
    }

    @PostMapping("/{action:scan|books|series|links}")
    public ResponseEntity<byte[]> start(@PathVariable String action,
                                        @RequestHeader(HttpHeaders.AUTHORIZATION) String authorization,
                                        @RequestBody String body) {
        return forward("/" + action, authorization, body);
    }

    @GetMapping("/jobs/{id:[a-f0-9]+}")
    public ResponseEntity<byte[]> job(@PathVariable String id,
                                      @RequestHeader(HttpHeaders.AUTHORIZATION) String authorization) {
        return forward("/jobs/" + id, authorization, null);
    }

    @PostMapping("/jobs/{id:[a-f0-9]+}/apply")
    public ResponseEntity<byte[]> apply(@PathVariable String id,
                                        @RequestHeader(HttpHeaders.AUTHORIZATION) String authorization,
                                        @RequestBody String body) {
        return forward("/jobs/" + id + "/apply", authorization, body);
    }

    private ResponseEntity<byte[]> forward(String path, String authorization, String body) {
        if (!secret.matches("[a-zA-Z0-9_-]{32,128}")) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Booknode module is disabled");
        }
        if (body != null && body.length() > 262144) {
            throw new ResponseStatusException(HttpStatus.PAYLOAD_TOO_LARGE, "Booknode request is too large");
        }
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(moduleUrl + path))
                .timeout(Duration.ofSeconds(35))
                .header(HttpHeaders.AUTHORIZATION, authorization)
                .header("X-Grimmory-User-Id", authentication.getAuthenticatedUser().getId().toString())
                .header("X-Booknode-Secret", secret);
        if (body != null) {
            request.header(HttpHeaders.CONTENT_TYPE, MediaType.APPLICATION_JSON_VALUE)
                    .POST(HttpRequest.BodyPublishers.ofString(body));
        }
        try {
            HttpResponse<byte[]> response = client.send(request.build(), HttpResponse.BodyHandlers.ofByteArray());
            return ResponseEntity.status(response.statusCode()).contentType(MediaType.APPLICATION_JSON)
                    .header(HttpHeaders.CACHE_CONTROL, "no-store").body(response.body());
        } catch (InterruptedException error) {
            Thread.currentThread().interrupt();
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Booknode request interrupted", error);
        } catch (IOException error) {
            throw new ResponseStatusException(HttpStatus.SERVICE_UNAVAILABLE, "Booknode module is unavailable", error);
        }
    }
}
