package com.accessibleconnect.backend.config;

import com.accessibleconnect.backend.auth.service.AuthService;
import com.accessibleconnect.backend.profile.entity.AccessibilityNeedType;
import com.accessibleconnect.backend.user.entity.AccountType;
import com.accessibleconnect.backend.user.repository.UserRepository;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.CommandLineRunner;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Profile;

import java.util.List;

@Configuration
@Profile("offline")
public class OfflineDataSeeder {

    private static final Logger log = LoggerFactory.getLogger(OfflineDataSeeder.class);

    @Bean
    public CommandLineRunner seedOfflineUsers(UserRepository userRepository, AuthService authService) {
        return args -> {
            if (userRepository.count() > 0) {
                return;
            }
            log.info("[Offline Seeder] Seeding default offline test accounts into local H2 database...");
            authService.register(
                    "Normal Local User",
                    "normal@sambhav.local",
                    "Password@123",
                    "9000000001",
                    AccountType.COMMON_USER,
                    List.of(),
                    "en",
                    "ISL",
                    "medium",
                    false,
                    "TEXT_AND_VOICE"
            );
            authService.register(
                    "Accessible Local User",
                    "deaf@sambhav.local",
                    "Password@123",
                    "9000000002",
                    AccountType.ACCESSIBILITY_USER,
                    List.of(AccessibilityNeedType.DEAF),
                    "en",
                    "ISL",
                    "medium",
                    false,
                    "SIGN_LANGUAGE"
            );
            log.info("[Offline Seeder] Seeded: normal@sambhav.local and deaf@sambhav.local (password: Password@123)");
        };
    }
}
